//! Memory upkeep of a normal install, as upstream's scheduled Dream and self-reflection do it. A run is one reached
//! slot, an item one model call. The Host picks what is due, writes each call's input, reads its reply and applies it;
//! the official plugin only keeps the clock, groups similar facts from their numbers and asks the model.
mod apply;
mod audience;
mod facts;
pub(crate) mod join;
pub(crate) mod manual;
mod material;
mod output;
mod publish;
mod sent;
mod taken;

use super::{rank, scope};
use crate::{Result, identity::new_id, settings};
use chrono::{DateTime, Timelike, Utc};
use facts::Fact;
pub(crate) use material::Prepared;
use output::Invalid;
pub(super) use output::NAME;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::{BTreeMap, BTreeSet, HashMap};
#[allow(unused_imports)] // The import calls it from a branch of its own.
pub(crate) use taken::{reached, taken_over};

/// Facts of one partition a page compares; the changed and the newest come first.
const PARTITION: usize = 1500;
/// A page ends after this many facts or pairs, which keeps it far below one frame.
const PAGE_FACTS: usize = 3000;
const PAGE_PAIRS: usize = 15_000;
/// A batch whose replies cannot be used this often is read past.
const FAILURES: i64 = 3;
/// What an item ends with when nobody knows what became of its request. Unless that is heard of later, its material is
/// never sent again.
const UNKNOWN: &str = "reply_unknown";

/// One model call of a run.
pub(crate) struct Item {
    pub id: String,
    pub kind: String,
    pub run: String,
    pub state: String,
    pub reason: Option<String>,
    pub attempt: i64,
    round: i64,
    pub execution: String,
    pub aliases: Value,
    /// The state of what its call was shown, as `material::state` reads it.
    fingerprint: String,
    /// The zone its run counts days in.
    pub zone: String,
}
impl Item {
    /// The key its paid call is kept under: one for the first call, one for the single repair, and others for each
    /// time a person asks for a known failure to be tried again.
    pub(crate) fn call(&self) -> String {
        if self.round == 1 {
            return format!("{}:{}", self.id, self.attempt);
        }
        format!("{}:{}:{}", self.id, self.round, self.attempt)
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
    Open(Box<Item>),
    /// A new item: the caller gives it an execution, then calls `opened`.
    New(String, Box<Prepared>),
    /// Nothing to ask now; the phase says what the run waits for.
    Idle(String),
}
pub(crate) enum Reply {
    Value(Value),
    Invalid(&'static str),
    Failed(&'static str),
    /// It was answered, and the answer can no longer be used.
    Unusable(&'static str),
    /// Nothing was sent, and in this run nothing will be.
    Skipped(&'static str),
}
/// The deployment as a call's text needs it.
pub(crate) struct Place<'a> {
    pub name: &'a str,
    pub zone: &'a str,
    pub vectors: Option<&'a str>,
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
/// the Host was down is made up for once, and one missed while the switch was off is not. One installation keeps the
/// memory at a time. `ready` says whether a model stands behind the kind.
pub(crate) async fn open(
    db: &mut SqliteConnection,
    plugin: &str,
    kind: &str,
    zone: &str,
    ready: bool,
) -> Result<Value> {
    open_at(
        db,
        plugin,
        kind,
        zone,
        ready,
        std::time::SystemTime::now().into(),
    )
    .await
}
async fn open_at(
    db: &mut SqliteConnection,
    plugin: &str,
    kind: &str,
    zone: &str,
    ready: bool,
    now: DateTime<Utc>,
) -> Result<Value> {
    let none = |reason: &str| Ok(json!({"run":null,"phase":null,"reason":reason}));
    let settings = settings::get();
    let (slot, zone) = if kind == "dream" {
        let hour = [settings.dream.hour];
        (slot(now, &settings.dream.zone, &hour)?, zone)
    } else {
        let own = settings.reflection.zone();
        (slot(now, own, &settings.reflection.hours)?, own)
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
        sqlx::query("INSERT INTO memory_upkeep_off(kind) VALUES(?) ON CONFLICT DO NOTHING")
            .bind(kind)
            .execute(&mut *db)
            .await?;
        unrun(db, plugin, kind, &slot).await?;
        return none("disabled");
    }
    let back = sqlx::query("DELETE FROM memory_upkeep_off WHERE kind=?")
        .bind(kind)
        .execute(&mut *db)
        .await?;
    if back.rows_affected() == 1 {
        // It may have been reached between the last look and the switch.
        unrun(db, plugin, kind, &slot).await?;
    }
    if let Some((run, owner, phase)) = running {
        if owner == plugin {
            if !ready {
                return none("no_model");
            }
            return Ok(json!({"run":run,"phase":phase,"reason":null}));
        }
        let installed: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM host_installations WHERE plugin=? AND enabled)",
        )
        .bind(owner)
        .fetch_one(&mut *db)
        .await?;
        if installed {
            return none("busy");
        }
        close(db, &run, "failed").await?;
    }
    if !ready {
        // Nobody to ask: the slot stays open until a model is configured.
        return none("no_model");
    }
    crate::upgrade::opened(db).await?;
    let run = new_id(db).await?;
    let phase = if kind == "dream" {
        "episodes"
    } else {
        "batches"
    };
    let new = sqlx::query("INSERT INTO memory_upkeep_runs(id,plugin,kind,slot,zone,state,phase) VALUES(?,?,?,?,?,'running',?) ON CONFLICT(kind,slot) DO NOTHING")
        .bind(&run).bind(plugin).bind(kind).bind(slot).bind(zone).bind(phase).execute(&mut *db).await?;
    if new.rows_affected() == 0 {
        return none("done");
    }
    Ok(json!({"run":run,"phase":phase,"reason":null}))
}
/// A run somebody asked for that has something for the plugin to do: one at work, or a plan to be organized.
pub(crate) async fn asked(
    db: &mut SqliteConnection,
    plugin: &str,
    kind: &str,
    ready: bool,
) -> Result<Value> {
    let found: Option<(String, String)> = if enabled(kind) {
        sqlx::query_as(
            "SELECT id,phase FROM memory_upkeep_runs r WHERE plugin=?1 AND kind=?2 AND event IS NOT NULL
              AND ((?3 AND state='running') OR (state='planned' AND (phase='organize' OR (?3
               AND EXISTS(SELECT 1 FROM memory_upkeep_items WHERE run=r.id AND preview='asked' AND state IN('queued','open'))))))
             ORDER BY state='planned',number LIMIT 1",
        )
        .bind(plugin)
        .bind(kind)
        .bind(ready)
        .fetch_optional(db)
        .await?
    } else {
        None
    };
    Ok(match found {
        Some((run, phase)) => json!({"run":run,"phase":phase,"reason":null}),
        None => json!({"run":null,"phase":null,"reason":"done"}),
    })
}
/// A slot of a time when its kind was switched off is not caught up on.
async fn unrun(db: &mut SqliteConnection, plugin: &str, kind: &str, slot: &str) -> Result<()> {
    sqlx::query("INSERT INTO memory_upkeep_runs(id,plugin,kind,slot,state,phase,completed_at) VALUES(?,?,?,?,'failed','finish',CURRENT_TIMESTAMP) ON CONFLICT DO NOTHING")
        .bind(new_id(db).await?).bind(plugin).bind(kind).bind(slot).execute(db).await?;
    Ok(())
}

struct Run {
    id: String,
    kind: String,
    phase: String,
    zone: String,
    calls: i64,
    selections: i64,
    /// Somebody asked for it: it looks at everything, however little is new.
    asked: bool,
    /// It waits for somebody to start it. Until then only what they want to preview is asked.
    planned: bool,
}
async fn run_of(db: &mut SqliteConnection, plugin: &str, run: &str) -> Result<Run> {
    let row = sqlx::query(
        "SELECT kind,phase,zone,calls,selections,event IS NOT NULL AS asked,state='planned' AS planned FROM memory_upkeep_runs
         WHERE id=? AND plugin=? AND state IN('planned','running')",
    )
    .bind(run)
    .bind(plugin)
    .fetch_optional(db)
    .await?
    .ok_or("no such upkeep run")?;
    Ok(Run {
        id: run.into(),
        kind: row.try_get("kind")?,
        phase: row.try_get("phase")?,
        zone: row.try_get("zone")?,
        calls: row.try_get("calls")?,
        selections: row.try_get("selections")?,
        asked: row.try_get("asked")?,
        planned: row.try_get("planned")?,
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
/// The places of a run that are taken: what turned out to have nothing to send takes none.
async fn count(db: &mut SqliteConnection, run: &str, kind: &str) -> Result<usize> {
    let found: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM memory_upkeep_items i WHERE run=? AND kind=?
          AND (state<>'skipped' OR EXISTS(SELECT 1 FROM memory_upkeep_sent t WHERE t.item=i.id))",
    )
    .bind(run)
    .bind(kind)
    .fetch_one(db)
    .await?;
    Ok(usize::try_from(found)?)
}

// ------------------------------------------------------------------ what is due

/// Conversations with enough unread messages, or old enough ones, the longest waiting first.
async fn plan_batches(db: &mut SqliteConnection, run: &str, asked: bool) -> Result<usize> {
    let settings = &settings::get().reflection;
    let room = settings
        .batches
        .saturating_sub(count(db, run, "reflect").await?);
    let rows: Vec<(String, i64)> = sqlx::query_as(
        &format!("SELECT e.entry_id,coalesce(c.through,0) AS after FROM {} LEFT JOIN memory_upkeep_cursors c ON c.entry=e.entry_id
         WHERE e.id>coalesce(c.through,0) AND {} AND {}
          AND NOT EXISTS(SELECT 1 FROM memory_upkeep_items i WHERE i.run=?5 AND i.kind='reflect' AND i.work=e.entry_id||':'||coalesce(c.through,0))
         GROUP BY e.entry_id HAVING ?6 OR count(*)>=?1 OR min(e.observed_at)<=unixepoch('subsec')*1000-?3
          OR sum((SELECT coalesce(sum(length(json_extract(j.value,'$.text'))),0) FROM json_each(e.envelope,'$.segments') j WHERE json_extract(j.value,'$.type')='text'))>=?2
         ORDER BY min(e.observed_at),e.entry_id LIMIT ?4", material::SAID, material::readable(), material::OURS),
    )
    .bind(settings.event_threshold)
    .bind(settings.character_threshold)
    .bind(settings.max_wait * 1000.0)
    .bind(i64::try_from(room)?)
    .bind(run)
    .bind(asked)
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
    sqlx::query("INSERT INTO memory_upkeep_cursors(entry,through) VALUES(?,?) ON CONFLICT(entry) DO UPDATE SET through=max(through,excluded.through),failing=NULL,failures=0")
        .bind(entry).bind(through).execute(db).await?;
    Ok(())
}

/// One request for each conversation with unread episodes. One that failed this night waits for the next, and one that
/// may not be sent again is left alone.
async fn plan_episodes(db: &mut SqliteConnection, run: &str) -> Result<usize> {
    if !settings::get().reflection.self_memory {
        return Ok(0);
    }
    let rows: Vec<(i64, String, Option<String>, Option<String>)> = sqlx::query_as(&format!(
        "SELECT u.number,n.id,n.space,CASE WHEN n.scope='private' THEN p.id END FROM memory_distill_pending u JOIN memory_facts f ON f.id=u.id
         JOIN entries n ON n.id=f.visibility_entry LEFT JOIN assignments s ON s.id=n.actor_stage LEFT JOIN persons p ON p.id=s.original_person
         LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id) WHERE n.closed_at IS NULL AND (n.scope='group' OR (s.status='active' AND p.enabled AND r.enabled))
          AND NOT EXISTS(SELECT 1 FROM memory_upkeep_sent t JOIN memory_upkeep_items i ON i.id=t.item
           WHERE t.purpose='distill' AND t.what='fact' AND t.number=u.number AND t.version=u.revision AND (i.run=? OR {})) ORDER BY u.number",
        sent::HELD
    ))
    .bind(run)
    .fetch_all(&mut *db)
    .await?;
    // One conversation of one account period: two chats of one person, or two of a group, are never read as one.
    let mut rooms: Vec<(String, Value, Vec<i64>)> = vec![];
    for (number, entry, space, person) in rows {
        match rooms.iter_mut().find(|r| r.0 == entry) {
            Some(room) => room.2.push(number),
            None => {
                let subject = json!({"entry":entry,"space":space,"person":person});
                rooms.push((entry, subject, vec![number]));
            }
        }
    }
    let mut left = settings::get()
        .dream
        .clusters
        .saturating_sub(count(db, run, "distill").await?);
    let mut queued = 0;
    for (_, mut subject, facts) in rooms {
        if left == 0 {
            break;
        }
        let work = scope::hash(&json!(facts));
        subject["facts"] = json!(facts);
        if enqueue(db, run, "distill", &work, &subject).await? {
            left -= 1;
            queued += 1;
        }
    }
    Ok(queued)
}

/// Queue the layers' comparisons: group core sets, episode indexes, then profiles. What is due is only looked up here;
/// the layers' own run begins and ends when this one publishes.
async fn plan_selections(db: &mut SqliteConnection, run: &mut Run) -> Result<()> {
    if publish::busy(db).await? {
        // An operator's own run publishes the night's changes.
        return phase(db, run, "finish").await;
    }
    let begun = publish::due(db, &run.zone).await?;
    let list = |value: &Value| value.as_array().cloned().unwrap_or_default();
    for due in list(&begun["resident"]["pending"]) {
        let owner = due["owner"].as_str().unwrap_or_default();
        if let Some(space) = owner.strip_prefix("space:")
            && !list(&due["unseen"]).is_empty()
        {
            let subject = json!({"space":space,"kept":due["kept"],"unseen":due["unseen"]});
            enqueue(db, &run.id, "resident", space, &subject).await?;
        }
    }
    for due in list(&begun["episodes"]) {
        let pool: Vec<i64> = serde_json::from_value(due["pool"].clone())?;
        if due["needs_selection"] == true && facts::self_on(db, &pool).await? {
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
    let run = run_of(db, plugin, run).await?;
    if run.phase != "organize" {
        return Err("run is not being organized".into());
    }
    let facts = facts::load(db, None).await?;
    let barred = sent::barred(db, "cluster").await?;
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
        if fact.partition.as_str() <= after || !fact.heard || barred.fact(fact.number) {
            continue;
        }
        let vector = vectors.remove(&fact.number);
        if profile.is_some() && vector.is_none() {
            continue;
        }
        let mark = seen.get(&fact.id);
        groups.entry(fact.partition).or_default().push(Compared {
            number: fact.number,
            changed: run.asked || mark.is_none_or(|(signature, _)| *signature != fact.signature),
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
    let dream = &settings::get().dream;
    let (mut shown, mut facts, mut pairs) = (vec![], 0, 0);
    let mut next = None;
    for partition in partitions {
        if facts > PAGE_FACTS || pairs > PAGE_PAIRS {
            next = shown.last().map(|p: &Value| p["key"].clone());
            break;
        }
        // A group of one compares nothing: that setting switches comparing off.
        let mut near = if dream.cluster < 2 {
            vec![]
        } else {
            neighbors(&partition.rows, dream.threshold)
        };
        near.sort_by(|a, b| b.2.total_cmp(&a.2).then((a.0, a.1).cmp(&(b.0, b.1))));
        near.truncate(PAGE_PAIRS);
        facts += partition.rows.len();
        pairs += near.len();
        shown.push(json!({"key":partition.key,
            "facts":partition.rows.iter().map(|r| json!([r.number,r.changed,r.tried])).collect::<Vec<_>>(),
            "pairs":near.iter().map(|(a, b, score)| json!([a,b,(score * 1e6).round() / 1e6])).collect::<Vec<_>>()}));
    }
    json!({"partitions":shown,"next":next,"cluster":dream.cluster})
}

/// Take the plan: groups of similar facts in the order they are asked about, and the new facts nothing resembles.
pub(crate) async fn queue(
    db: &mut SqliteConnection,
    plugin: &str,
    run: &str,
    clusters: &[Vec<i64>],
    reviewed: &[i64],
) -> Result<Value> {
    let mut run = run_of(db, plugin, run).await?;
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
        // Only what can be sent takes a place. Its text is written anew when its turn comes.
        let place = Place {
            name: "",
            zone: &run.zone,
            vectors: None,
        };
        let unable = match material::prepare(db, "cluster", &subject, &place).await? {
            material::Outcome::Ready(_) => None,
            material::Outcome::Skip(reason) => Some(reason),
        };
        enqueue(db, &run.id, "cluster", &fingerprint, &subject).await?;
        let Some(reason) = unable else {
            queued += 1;
            continue;
        };
        sqlx::query("UPDATE memory_upkeep_items SET state='skipped',reason=? WHERE run=? AND kind='cluster' AND work=? AND state='queued'")
            .bind(reason).bind(&run.id).bind(&fingerprint).execute(&mut *db).await?;
        // The next night plans it behind the others.
        tried(db, &subject).await?;
    }
    let isolated: Vec<Fact> = reviewed.iter().filter_map(|n| found.remove(n)).collect();
    facts::checkpoint(db, &isolated.iter().collect::<Vec<_>>()).await?;
    phase(db, &mut run, "clusters").await?;
    Ok(json!({"queued":queued}))
}

// ------------------------------------------------------------------ items

pub(crate) async fn item(db: &mut SqliteConnection, plugin: &str, id: &str) -> Result<Item> {
    let row = sqlx::query(
        "SELECT i.*,r.zone FROM memory_upkeep_items i JOIN memory_upkeep_runs r ON r.id=i.run WHERE i.id=? AND r.plugin=?",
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
        round: row.try_get("round")?,
        execution: row
            .try_get::<Option<String>, _>("execution")?
            .unwrap_or_default(),
        aliases: row
            .try_get::<Option<&str>, _>("aliases")?
            .map(serde_json::from_str)
            .transpose()?
            .unwrap_or_default(),
        fingerprint: row.try_get("fingerprint")?,
        zone: row.try_get("zone")?,
    })
}
/// Settle an item for good. What its request carried is then known, or is never sent again.
async fn end(
    db: &mut SqliteConnection,
    item: &str,
    state: &str,
    reason: Option<&str>,
) -> Result<()> {
    let row: Option<(String, String, Option<String>)> = sqlx::query_as(
        "SELECT kind,subject,aliases FROM memory_upkeep_items WHERE id=? AND state IN('queued','open')",
    )
    .bind(item)
    .fetch_optional(&mut *db)
    .await?;
    let Some((kind, subject, aliases)) = row else {
        return Ok(());
    };
    sqlx::query(
        "UPDATE memory_upkeep_items SET state=?,reason=?,input=NULL,aliases=NULL,preview=NULL WHERE id=?",
    )
    .bind(state)
    .bind(reason)
    .bind(item)
    .execute(&mut *db)
    .await?;
    let reason = reason.unwrap_or_default();
    let aliases: Value = serde_json::from_str(aliases.as_deref().unwrap_or("null"))?;
    let subject: Value = serde_json::from_str(&subject)?;
    if state != "failed" {
        return Ok(());
    }
    if kind == "profile"
        && !matches!(reason, "not_sent" | "unavailable" | "changed")
        && let (Some(person), Some(audience)) =
            (aliases["person_id"].as_str(), aliases["audience"].as_str())
    {
        // The next night asks about others first.
        super::profiles::tried(db, person, audience).await?;
    } else if kind == "reflect"
        && let Some(entry) = subject["entry"].as_str()
        && let Some(through) = aliases["through"].as_i64()
    {
        if reason == UNKNOWN {
            // Read past, unless the run ended before its walk did: then what comes of it is still to be heard.
            if !sent::waits(db, item).await? {
                advance(db, entry, through).await?;
            }
        } else if reason.starts_with("invalid_output") {
            // The same batch, never usable, is read past in the end. An outage never skips one.
            sqlx::query("INSERT INTO memory_upkeep_cursors(entry,through,failing,failures) VALUES(?1,?2,?3,1) ON CONFLICT(entry) DO UPDATE SET
                failures=CASE WHEN failing IS excluded.failing THEN failures+1 ELSE 1 END,failing=excluded.failing")
                .bind(entry).bind(subject["after"].as_i64()).bind(through).execute(&mut *db).await?;
            sqlx::query("UPDATE memory_upkeep_cursors SET through=failing,failing=NULL,failures=0 WHERE entry=? AND failures>=?")
                .bind(entry).bind(FAILURES).execute(db).await?;
        }
    }
    Ok(())
}
/// Every model an item was sent to refused it for certain.
pub(crate) async fn refused(db: &mut SqliteConnection, item: &str) -> Result<()> {
    heard(db, item, "refused").await
}
/// Settle the request an item had out, by itself: whatever became of the item or of its run, and applying nothing. An
/// item that ended because nobody knew is then one its run did not get to.
pub(crate) async fn heard(db: &mut SqliteConnection, item: &str, state: &str) -> Result<()> {
    if sent::became(db, item, state).await? && state != "unknown" {
        sqlx::query("UPDATE memory_upkeep_items SET state='skipped',reason='run_closed' WHERE id=? AND state='failed' AND reason=?")
            .bind(item).bind(UNKNOWN).execute(db).await?;
    }
    Ok(())
}
/// The run's column that counts requests of this kind, and how many it may send. Reflection's limit is the day's.
fn most(kind: &str) -> (&'static str, Option<i64>) {
    let settings = settings::get();
    match kind {
        "resident" | "episodes" | "profile" => ("selections", Some(settings.retrieval.selections)),
        "reflect" => ("calls", None),
        _ => ("calls", Some(settings.dream.calls)),
    }
}
/// Whether a run may still send a request of this kind.
fn room(run: &Run, kind: &str) -> bool {
    let (column, most) = most(kind);
    let used = if column == "calls" {
        run.calls
    } else {
        run.selections
    };
    most.is_none_or(|most| used < most)
}
/// Whether the run of an item may still send a request for it.
pub(crate) async fn may_leave(db: &mut SqliteConnection, item: &Item) -> Result<bool> {
    let run: Option<String> = sqlx::query_scalar(
        "SELECT plugin FROM memory_upkeep_runs WHERE id=? AND state IN('planned','running')",
    )
    .bind(&item.run)
    .fetch_optional(&mut *db)
    .await?;
    match run {
        Some(plugin) => Ok(room(&run_of(db, &plugin, &item.run).await?, &item.kind)),
        None => Ok(false),
    }
}
/// Count one request against its run and record what it carries, in the transaction that lets it leave: a repair and
/// each fallback count as the first one does. Over the limit nothing leaves.
pub(crate) async fn leaving(db: &mut SqliteConnection, execution: &str) -> Result<()> {
    let row: Option<(String, String, String, String, String)> = sqlx::query_as(
        "SELECT id,run,kind,subject,aliases FROM memory_upkeep_items WHERE execution=? AND state='open'",
    )
    .bind(execution)
    .fetch_optional(&mut *db)
    .await?;
    let Some((id, run, kind, subject, aliases)) = row else {
        return Ok(());
    };
    let aliases: Value = serde_json::from_str(&aliases)?;
    let purpose = sent::purpose(&kind, aliases["audience"].as_str());
    sent::out(db, &id, &purpose, &aliases["sent"]).await?;
    let (column, most) = most(&kind);
    let counted = sqlx::query(&format!(
        "UPDATE memory_upkeep_runs SET {column}={column}+1 WHERE id=?1 AND (?2 IS NULL OR {column}<?2)"
    ))
    .bind(run)
    .bind(most)
    .execute(&mut *db)
    .await?;
    if counted.rows_affected() != 1 {
        return Err(Box::new(crate::model::attempt::BudgetExhausted(
            "upkeep_run_limit_reached",
        )));
    }
    sqlx::query("UPDATE memory_upkeep_items SET sent=sent+1 WHERE id=?")
        .bind(&id)
        .execute(&mut *db)
        .await?;
    if kind == "cluster" {
        // Asked about, whatever comes of it: the next night asks about others first.
        tried(db, &serde_json::from_str(&subject)?).await?;
    }
    Ok(())
}
/// A group's turn is over: the plans to come put those never tried first.
async fn tried(db: &mut SqliteConnection, group: &Value) -> Result<()> {
    sqlx::query("INSERT INTO memory_upkeep_checkpoints(fact,signature,tried_at) SELECT id,'',strftime('%Y-%m-%dT%H:%M:%fZ','now') FROM memory_facts
        WHERE number IN(SELECT value FROM json_each(?)) ON CONFLICT(fact) DO UPDATE SET tried_at=excluded.tried_at")
        .bind(group["facts"].to_string()).execute(db).await?;
    Ok(())
}

/// The next model call of a run: the open item again after a crash, else the next queued one with its input written.
pub(crate) async fn claim(
    db: &mut SqliteConnection,
    plugin: &str,
    run: &str,
    place: &Place<'_>,
) -> Result<Claim> {
    let mut run = run_of(db, plugin, run).await?;
    loop {
        let row: Option<(String, String, String, String)> = sqlx::query_as(
            "SELECT id,kind,subject,state FROM memory_upkeep_items WHERE run=? AND state IN('open','queued') AND (NOT ? OR preview='asked')
             ORDER BY state='queued',ordinal LIMIT 1",
        )
        .bind(&run.id)
        .bind(run.planned)
        .fetch_optional(&mut *db)
        .await?;
        let Some((id, kind, subject, state)) = row else {
            if run.planned && run.phase != "organize" {
                return Ok(Claim::Idle("planned".into()));
            }
            match run.phase.clone().as_str() {
                "batches" => {
                    if plan_batches(db, &run.id, run.asked).await? == 0 {
                        phase(db, &mut run, "finish").await?;
                    }
                }
                "episodes" => {
                    if plan_episodes(db, &run.id).await? == 0 {
                        phase(db, &mut run, "organize").await?;
                    }
                }
                "clusters" => plan_selections(db, &mut run).await?,
                "select" => phase(db, &mut run, "finish").await?,
                waiting => return Ok(Claim::Idle(waiting.into())),
            }
            continue;
        };
        if state == "open" {
            return Ok(Claim::Open(Box::new(item(db, plugin, &id).await?)));
        }
        if !room(&run, &kind) {
            end(db, &id, "skipped", Some("budget")).await?;
            continue;
        }
        let subject: Value = serde_json::from_str(&subject)?;
        let here = Place {
            zone: &run.zone,
            ..*place
        };
        match material::prepare(db, &kind, &subject, &here).await? {
            material::Outcome::Skip(reason) => end(db, &id, "skipped", Some(reason)).await?,
            material::Outcome::Ready(prepared) => return Ok(Claim::New(id, prepared)),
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
    let mut aliases = prepared.aliases.clone();
    aliases["used"] = json!(prepared.facts);
    aliases["said"] = json!(prepared.said);
    aliases["replies"] = json!(prepared.replies);
    aliases["sent"] = material::holds(db, prepared).await?;
    let fingerprint = material::state(db, &aliases)
        .await?
        .ok_or("upkeep material is not readable")?;
    sqlx::query("UPDATE memory_upkeep_items SET state='open',execution=?,input=?,aliases=?,fingerprint=? WHERE id=? AND state='queued'")
        .bind(execution).bind(prepared.input.to_string()).bind(aliases.to_string()).bind(fingerprint).bind(id).execute(&mut *db).await?;
    item(db, plugin, id).await
}
/// Give the one repair of an item its own execution, which rests on all that the first one did: the first keeps its
/// unusable reply for good, and no execution carries two requests at once.
pub(crate) async fn repaired(
    db: &mut SqliteConnection,
    item: &Item,
    execution: &str,
) -> Result<()> {
    inherit(db, execution, &item.execution).await?;
    sqlx::query("UPDATE memory_upkeep_items SET execution=?1 WHERE execution=?2 AND state='open'")
        .bind(execution)
        .bind(&item.execution)
        .execute(db)
        .await?;
    Ok(())
}
/// Rest an answer that shows what an item read on everything that item rests on.
async fn inherit(db: &mut SqliteConnection, execution: &str, from: &str) -> Result<()> {
    for copy in [
        "INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,event FROM main_dependencies WHERE execution=?2",
        "INSERT OR IGNORE INTO memory_reads(fact,revision,execution) SELECT fact,revision,?1 FROM memory_reads WHERE execution=?2",
    ] {
        sqlx::query(copy)
            .bind(execution)
            .bind(from)
            .execute(&mut *db)
            .await?;
    }
    Ok(())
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

/// Whether this is the one request the item behind an execution may make: the Host names it, not the plugin.
pub(crate) async fn admits(
    db: &mut SqliteConnection,
    execution: &str,
    call: &str,
    purpose: &str,
) -> Result<bool> {
    let row: Option<(String, String)> = sqlx::query_as(
        "SELECT i.id,r.plugin FROM memory_upkeep_items i JOIN memory_upkeep_runs r ON r.id=i.run WHERE i.execution=?",
    )
    .bind(execution)
    .fetch_optional(&mut *db)
    .await?;
    let Some((id, plugin)) = row else {
        return Ok(true);
    };
    let item = item(db, &plugin, &id).await?;
    Ok(item.call() == call && item.purpose() == purpose)
}
/// Whether the item behind an execution may still be asked about: open, unchanged, held by no other item, and its kind
/// switched on.
pub(crate) async fn current(db: &mut SqliteConnection, execution: &str) -> Result<()> {
    let row: Option<(String, String, String, String, String)> = sqlx::query_as(
        "SELECT i.id,i.kind,i.aliases,i.fingerprint,r.kind FROM memory_upkeep_items i JOIN memory_upkeep_runs r ON r.id=i.run
         WHERE i.execution=? AND i.state='open' AND (r.state='running' OR (r.state='planned' AND i.preview IS NOT NULL))",
    )
    .bind(execution)
    .fetch_optional(&mut *db)
    .await?;
    let Some((id, asks, aliases, fingerprint, kind)) = row else {
        return Err("upkeep item is settled".into());
    };
    let aliases: Value = serde_json::from_str(&aliases)?;
    if crate::privacy::source::execution_erased(db, execution, None).await?
        || !unchanged(db, &kind, &aliases, &fingerprint).await?
        || sent::elsewhere(
            db,
            &id,
            &sent::purpose(&asks, aliases["audience"].as_str()),
            &aliases["sent"],
        )
        .await?
    {
        return Err("upkeep item changed".into());
    }
    Ok(())
}
/// Whether everything a call was shown still stands as it was shown. The one check before its request leaves, before a
/// repair does, before its reply is applied and before what it chose is published.
async fn unchanged(
    db: &mut SqliteConnection,
    kind: &str,
    shown: &Value,
    fingerprint: &str,
) -> Result<bool> {
    Ok(enabled(kind) && material::state(db, shown).await?.as_deref() == Some(fingerprint))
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
    let stopped: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM memory_upkeep_runs WHERE id=? AND plugin=? AND state='cancelled')",
    )
    .bind(&open.run)
    .bind(plugin)
    .fetch_one(&mut *db)
    .await?;
    if stopped {
        // Its run was cancelled while the request was out. What became of the request is written down, which is all another
        // run asks; the answer itself changes nothing unless the run goes on, and then it is read from its receipt.
        match reply {
            Reply::Value(_) | Reply::Invalid(_) | Reply::Unusable(_) => {
                sent::became(db, id, "answered").await?;
            }
            Reply::Failed("model_refused") => refused(db, id).await?,
            Reply::Failed(UNKNOWN) => {
                sent::became(db, id, "unknown").await?;
                end(db, id, "failed", Some(UNKNOWN)).await?;
            }
            Reply::Failed(_) | Reply::Skipped(_) => {}
        }
        return Ok((item(db, plugin, id).await?, false));
    }
    let run = run_of(db, plugin, &open.run).await?;
    match &reply {
        Reply::Value(_) | Reply::Invalid(_) | Reply::Unusable(_) => {
            sent::became(db, id, "answered").await?;
        }
        Reply::Failed("model_refused") => refused(db, id).await?,
        Reply::Failed(UNKNOWN) => {
            sent::became(db, id, "unknown").await?;
        }
        Reply::Failed(_) | Reply::Skipped(_) => {}
    }
    if !run.planned {
        // What a preview showed is applied from the receipt itself.
        sqlx::query("UPDATE memory_upkeep_items SET held=NULL WHERE id=?")
            .bind(id)
            .execute(&mut *db)
            .await?;
    }
    let outcome: Result<apply::Done> = match reply {
        Reply::Failed(reason) | Reply::Unusable(reason) => Ok(("failed", Some(reason.to_owned()))),
        Reply::Skipped(reason) => Ok(("skipped", Some(reason.to_owned()))),
        Reply::Invalid(reason) => Err(Invalid(reason).into()),
        Reply::Value(_) if !unchanged(db, &run.kind, &open.aliases, &open.fingerprint).await? => {
            Ok(("failed", Some("changed".into())))
        }
        Reply::Value(value) => {
            sqlx::query("SAVEPOINT upkeep_item")
                .execute(&mut *db)
                .await?;
            let done = apply::settle(db, &open, &value).await;
            if done.is_err() || run.planned {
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
            if done.is_ok() && run.planned {
                // It could be applied: it is shown, and waits.
                sqlx::query("UPDATE memory_upkeep_items SET preview='ready',held=? WHERE id=?")
                    .bind(value.to_string())
                    .bind(id)
                    .execute(&mut *db)
                    .await?;
                return Ok((open, false));
            }
            done
        }
    };
    let (state, reason) = match outcome {
        Ok(done) => done,
        Err(error) => match error.downcast_ref::<Invalid>() {
            Some(invalid) => {
                if open.attempt == 1 && room(&run, &open.kind) {
                    sqlx::query("UPDATE memory_upkeep_items SET attempt=2,sent=0 WHERE id=?")
                        .bind(id)
                        .execute(&mut *db)
                        .await?;
                    return Ok((item(db, plugin, id).await?, true));
                }
                ("failed", Some(format!("invalid_output:{invalid}")))
            }
            // The reasons are this module's own words; a database error names no text of a memory.
            None if error.is::<sqlx::Error>() => ("failed", Some("not_written".into())),
            None => ("failed", Some(crate::said(&*error))),
        },
    };
    end(db, id, state, reason.as_deref()).await?;
    Ok((item(db, plugin, id).await?, false))
}

/// The items whose request nobody has heard the end of yet and no run asks for any more: their run is over or was
/// cancelled, or they ended before it.
pub(crate) async fn late(db: &mut SqliteConnection, plugin: &str) -> Result<Vec<String>> {
    Ok(sqlx::query_scalar(
        "SELECT i.id FROM memory_upkeep_items i JOIN memory_upkeep_runs r ON r.id=i.run WHERE r.plugin=?
          AND NOT(i.state='open' AND r.state IN('planned','running')) AND EXISTS(SELECT 1 FROM memory_upkeep_sent t WHERE t.item=i.id AND t.state='out') ORDER BY i.number",
    )
    .bind(plugin)
    .fetch_all(db)
    .await?)
}

// ------------------------------------------------------------------ end and undo

/// End a run. What it had chosen and not published is dropped.
async fn close(db: &mut SqliteConnection, run: &str, state: &str) -> Result<()> {
    shut(db, run).await?;
    sqlx::query("UPDATE memory_upkeep_runs SET state=?,phase='finish',completed_at=CURRENT_TIMESTAMP WHERE id=?")
        .bind(state).bind(run).execute(db).await?;
    Ok(())
}
/// End everything a run has left to do. A request that is out goes on being out until somebody hears what became of it.
async fn shut(db: &mut SqliteConnection, run: &str) -> Result<()> {
    let sent: Vec<String> = sqlx::query_scalar(
        "SELECT id FROM memory_upkeep_items i WHERE run=? AND state='open' AND EXISTS(SELECT 1 FROM memory_upkeep_sent t WHERE t.item=i.id AND t.state='out')",
    )
    .bind(run)
    .fetch_all(&mut *db)
    .await?;
    for item in sent {
        end(db, &item, "failed", Some(UNKNOWN)).await?;
    }
    sqlx::query("UPDATE memory_upkeep_items SET state='skipped',reason='run_closed',input=NULL,aliases=NULL,preview=NULL WHERE run=? AND state IN('queued','open')")
        .bind(run).execute(&mut *db).await?;
    sqlx::query("UPDATE memory_upkeep_items SET held=NULL WHERE run=? AND held IS NOT NULL")
        .bind(run)
        .execute(db)
        .await?;
    Ok(())
}
/// End a run whose calls are settled: publish the resident set, the episode indexes and the profiles together.
pub(crate) async fn finish(
    db: &mut SqliteConnection,
    plugin: &str,
    run: &str,
) -> Result<(Value, bool)> {
    let ended: Option<String> = sqlx::query_scalar(
        "SELECT state FROM memory_upkeep_runs WHERE id=? AND plugin=? AND state<>'running'",
    )
    .bind(run)
    .bind(plugin)
    .fetch_optional(&mut *db)
    .await?;
    let new = ended.is_none();
    if new {
        let open = run_of(db, plugin, run).await?;
        if open.phase != "finish" {
            return Err("run is not done".into());
        }
        if open.kind == "dream" {
            publish::publish(db, &open).await?;
        }
        let state = if publish::failed(db, run).await? {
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
    let items: BTreeMap<String, i64> = sqlx::query_as::<_, (String, i64)>(
        "SELECT state,count(*) FROM memory_upkeep_items WHERE run=? GROUP BY state",
    )
    .bind(run)
    .fetch_all(db)
    .await?
    .into_iter()
    .collect();
    Ok((json!({"run":run,"state":state,"items":items}), new))
}

/// Undo one operation, or a run's newest first. It stops at the first that a later change rests on. An installation
/// takes back its own runs only.
pub(crate) async fn rollback(
    db: &mut SqliteConnection,
    plugin: Option<&str>,
    run: Option<&str>,
    operation: Option<i64>,
) -> Result<Value> {
    if run.is_some() == operation.is_some() {
        return Err("name one run or one operation".into());
    }
    let rows: Vec<(i64, String, Option<String>)> = sqlx::query_as(
        "SELECT o.id,r.state,o.rolled_back_at FROM memory_upkeep_operations o JOIN memory_upkeep_items i ON i.id=o.item JOIN memory_upkeep_runs r ON r.id=i.run
         WHERE (?1 IS NULL OR r.plugin=?1) AND (r.id=?2 OR o.id=?3) ORDER BY o.id DESC",
    )
    .bind(plugin)
    .bind(run)
    .bind(operation)
    .fetch_all(&mut *db)
    .await?;
    if rows.is_empty() && operation.is_some() {
        return Err(crate::refused("no_such_operation"));
    }
    if rows.iter().any(|(_, state, _)| state == "running") {
        return Err(crate::refused("run_in_progress"));
    }
    let (mut done, mut moved) = (vec![], BTreeMap::new());
    for (id, _, back) in rows {
        if back.is_some() && operation.is_none() {
            continue;
        }
        let result = apply::rollback(db, id, &mut moved).await?;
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
