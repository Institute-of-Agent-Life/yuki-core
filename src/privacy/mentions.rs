//! Another person's message stays when somebody it mentions is forgotten; the number it held does not.
//! A message is touched only when one of its mentions belongs to the forgotten person at the time it
//! was sent, so a number later given to somebody else keeps that person's mentions.
//!
//! Each cleaned message keeps one `mention_cleanups` row per forget: which of its mentions were the
//! person's and which of their accounts' numbers left the text. A redelivery is compared by that row, never
//! by who holds the number by then, and what was made from the message is cleaned by the same numbers.
mod derived;
mod holders;
mod memories;
mod text;

use super::source;
use crate::{
    Result,
    ingress::admit::{Frame, Segment},
    memory::{evidence, extract},
};
use derived::json_keys;
use holders::{Held, held, stages};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, BTreeSet};
use text::{Names, annotate, clean, redact, redact_sent};

/// The mentions of one message, with the time and the platform account space they are read in.
struct Mentions {
    rows: Vec<Value>,
    platform: String,
    namespace: String,
    at: i64,
    dated: bool,
}

/// What one forget took out of one message.
struct Cleanup {
    watermark: i64,
    hits: BTreeSet<usize>,
    stages: Vec<String>,
}
impl Cleanup {
    async fn note(&self, db: &mut SqliteConnection, event: i64) -> Result<()> {
        sqlx::query(
            "INSERT INTO mention_cleanups(event,watermark,mentions,stages) VALUES(?,?,?,?)",
        )
        .bind(event)
        .bind(self.watermark)
        .bind(serde_json::to_string(&self.hits)?)
        .bind(serde_json::to_string(&self.stages)?)
        .execute(db)
        .await?;
        Ok(())
    }
}

impl Mentions {
    fn new(
        rows: Vec<Value>,
        (platform, namespace): (String, String),
        occurred: Option<i64>,
        observed: i64,
    ) -> Self {
        Self {
            rows,
            platform,
            namespace,
            // The clock `assignment::resolve` attributed the mention by.
            at: occurred.filter(|at| *at <= observed).unwrap_or(observed),
            dated: occurred.is_some(),
        }
    }

    /// The mentions of these people. One that admission could not attribute is theirs when they held
    /// the account at that time.
    fn hits(&self, people: &[String], held: &[&Held]) -> BTreeSet<usize> {
        self.rows
            .iter()
            .enumerate()
            .filter(|(_, row)| {
                if let Some(original) = row["original"].as_str() {
                    return people.iter().any(|person| person == original);
                }
                row["assignment"].is_null()
                    && held.iter().any(|h| match row["account"].as_str() {
                        Some(account) => account == h.account,
                        None => row["native"].as_str() == Some(h.native.as_str()),
                    })
            })
            .map(|(n, _)| n)
            .collect()
    }

    /// Take the people out of the message, or do nothing when no mention in it is theirs. Returns what
    /// was done and the names they went by in it.
    fn clean(
        &mut self,
        frame: &mut Frame,
        people: &[String],
        held: &[Held],
        watermark: i64,
    ) -> Option<(Cleanup, Names)> {
        let theirs: Vec<&Held> = held
            .iter()
            .filter(|h| {
                h.at(&self.platform, &self.namespace, Some(self.at))
                    || (!self.dated && h.at(&self.platform, &self.namespace, None))
            })
            .collect();
        let hits = self.hits(people, &theirs);
        if hits.is_empty() {
            return None;
        }
        // A mention resolved to the person by itself says which of their accounts it named.
        let named = |h: &Held| {
            h.platform == self.platform
                && h.namespace == self.namespace
                && hits
                    .iter()
                    .any(|n| self.rows[*n]["native"].as_str() == Some(h.native.as_str()))
        };
        let theirs: Vec<&Held> = held
            .iter()
            .filter(|h| named(h) || theirs.iter().any(|t| t.stage == h.stage))
            .collect();
        let mut names: Names = theirs
            .iter()
            .map(|h| h.native.clone())
            .chain(people.iter().cloned())
            .collect();
        redact(frame, &hits, &mut names);
        annotate(&mut self.rows, frame, &hits);
        let stages = theirs.iter().map(|h| h.stage.clone()).collect();
        Some((
            Cleanup {
                watermark,
                hits,
                stages,
            },
            names,
        ))
    }
}

/// Rewrite one stored message with everything kept beside its text. Returns the names it went by, or
/// nothing when no mention in it is theirs.
async fn rewrite(
    db: &mut SqliteConnection,
    event: i64,
    people: &[String],
    held: &[Held],
    watermark: i64,
) -> Result<Option<Names>> {
    let (envelope, mentions, occurred, observed, platform, namespace): (
        String,
        String,
        Option<i64>,
        i64,
        String,
        String,
    ) = sqlx::query_as(
        "SELECT e.envelope,e.mentions,e.occurred_at,e.observed_at,a.platform,a.namespace
         FROM events e JOIN accounts a ON a.id=e.account_id WHERE e.id=?",
    )
    .bind(event)
    .fetch_one(&mut *db)
    .await?;
    let mut mentions = Mentions::new(
        serde_json::from_str(&mentions)?,
        (platform, namespace),
        occurred,
        observed,
    );
    let mut frame: Frame = serde_json::from_str(&envelope)?;
    let Some((cleanup, names)) = mentions.clean(&mut frame, people, held, watermark) else {
        return Ok(None);
    };
    // A quote stays evidence only while its version is the message's own, so note which are now.
    let quotes: Vec<(i64, String, String)> = sqlx::query_as(
        "SELECT id,quote,source_version FROM memory_evidence WHERE event=? AND quote IS NOT NULL ORDER BY id",
    )
    .bind(event)
    .fetch_all(&mut *db)
    .await?;
    let mut current = BTreeSet::new();
    for (id, quote, version) in &quotes {
        if evidence::event_proof(db, event, quote)
            .await
            .is_ok_and(|proof| proof.version == *version)
        {
            current.insert(*id);
        }
    }
    cleanup.note(db, event).await?;
    sqlx::query("UPDATE events SET envelope=?,mentions=? WHERE id=?")
        .bind(serde_json::to_string(&frame)?)
        .bind(serde_json::to_string(&mentions.rows)?)
        .bind(event)
        .execute(&mut *db)
        .await?;
    for (position, segment) in frame.segments.iter().enumerate() {
        if let Segment::Media { reference, .. } = segment {
            sqlx::query("UPDATE media_sources SET origin=? WHERE event=? AND segment=? AND origin IS NOT NULL AND origin!=?")
                .bind(reference)
                .bind(event)
                .bind(i64::try_from(position)?)
                .bind(reference)
                .execute(&mut *db)
                .await?;
        }
    }
    let speech: Vec<(i64, String)> =
        sqlx::query_as("SELECT segment,text FROM history_transcripts WHERE source=?")
            .bind(event)
            .fetch_all(&mut *db)
            .await?;
    for (segment, text) in speech {
        sqlx::query("UPDATE history_transcripts SET text=? WHERE source=? AND segment=?")
            .bind(clean(&text, &names))
            .bind(event)
            .bind(segment)
            .execute(&mut *db)
            .await?;
    }
    for (id, quote, version) in quotes {
        let quote = clean(&quote, &names);
        let version = if current.contains(&id) {
            evidence::event_proof(db, event, &quote)
                .await
                .map_or(version, |proof| proof.version)
        } else {
            version
        };
        sqlx::query("UPDATE OR REPLACE memory_evidence SET quote=?,source_version=? WHERE id=?")
            .bind(quote)
            .bind(version)
            .bind(id)
            .execute(&mut *db)
            .await?;
    }
    Ok(Some(names))
}

type Sent = (i64, String, String, String, Option<i64>, String, String);

/// Yuki's own messages that mention the person: the retained delivery and its planned part. A number in one is
/// whoever held it when the message was composed; an older part does not say when, so its receipt stands in.
/// Returns the deliveries, and apart from them the executions whose message has no receipt.
async fn rewrite_sent(
    db: &mut SqliteConnection,
    people: &[String],
    held: &[Held],
    watermark: i64,
) -> Result<(BTreeMap<i64, Names>, BTreeMap<String, Names>)> {
    let numbers = holders::numbers(held)?;
    let theirs = |platform: &str, namespace: &str, at| -> Vec<&Held> {
        held.iter()
            .filter(|h| h.at(platform, namespace, at))
            .collect()
    };
    let natives = |theirs: &[&Held]| -> Names { theirs.iter().map(|h| h.native.clone()).collect() };
    let rows: Vec<Sent> = sqlx::query_as(
        "SELECT o.id,o.namespace,o.child,o.body,coalesce(p.planned_at,o.observed_at),a.platform,a.namespace
         FROM social_outbound o JOIN assignments b ON b.id=o.stage JOIN accounts a ON a.id=b.account_id
         LEFT JOIN social_parts p ON p.namespace=o.namespace AND p.child=o.child
         WHERE EXISTS(SELECT 1 FROM json_each(?) n WHERE instr(o.body,n.value)>0) ORDER BY o.id",
    )
    .bind(&numbers)
    .fetch_all(&mut *db)
    .await?;
    let mut changed = BTreeMap::new();
    for (id, execution, child, body, at, platform, namespace) in rows {
        let mut body: Value = serde_json::from_str(&body)?;
        let theirs = theirs(&platform, &namespace, at);
        let mut names = natives(&theirs);
        if !redact_sent(&mut body, &names) {
            continue;
        }
        let body = body.to_string();
        sqlx::query("UPDATE social_outbound SET body=? WHERE id=?")
            .bind(&body)
            .bind(id)
            .execute(&mut *db)
            .await?;
        sqlx::query("UPDATE social_parts SET params=? WHERE namespace=? AND child=?")
            .bind(&body)
            .bind(execution)
            .bind(child)
            .execute(&mut *db)
            .await?;
        // A plugin holds this message by its delivery event.
        sqlx::query(
            "INSERT OR IGNORE INTO mention_cleanups(event,watermark,mentions,stages)
             SELECT event,?,'[]',? FROM personal_deliveries WHERE outbound=?",
        )
        .bind(watermark)
        .bind(serde_json::to_string(
            &theirs.iter().map(|h| &h.stage).collect::<Vec<_>>(),
        )?)
        .bind(id)
        .execute(&mut *db)
        .await?;
        names.extend(people.iter().cloned());
        changed.insert(id, names);
    }
    let rows: Vec<(String, String, Option<i64>, String, String)> = sqlx::query_as(
        "SELECT p.namespace,p.params,p.planned_at,a.platform,a.namespace FROM social_parts p
         JOIN social_plans l ON l.namespace=p.namespace AND l.operation_id=p.operation_id
         JOIN assignments b ON b.id=l.stage JOIN accounts a ON a.id=b.account_id
         WHERE NOT EXISTS(SELECT 1 FROM social_outbound o WHERE o.namespace=p.namespace AND o.child=p.child)
         AND EXISTS(SELECT 1 FROM json_each(?) n WHERE instr(p.params,n.value)>0)",
    )
    .bind(&numbers)
    .fetch_all(&mut *db)
    .await?;
    let mut unconfirmed: BTreeMap<String, Names> = BTreeMap::new();
    for (execution, params, at, platform, namespace) in rows {
        let names = natives(&theirs(&platform, &namespace, at));
        if redact_sent(&mut serde_json::from_str(&params)?, &names) {
            let shown = unconfirmed.entry(execution).or_default();
            shown.extend(names);
            shown.extend(people.iter().cloned());
        }
    }
    Ok((changed, unconfirmed))
}

/// An extraction keeps the names each member of the group went by, which its request never carried. Take the
/// person out of them and keep the batch bound to the same messages, so that one already paid for is saved and
/// one waiting to be sent does not stop the group.
async fn rebind_extractions(db: &mut SqliteConnection, family: &str) -> Result<()> {
    let rows: Vec<(String, i64, String, String)> = sqlx::query_as(
        "SELECT s.batch,s.event,s.version,s.subjects FROM extraction_sources s JOIN extraction_batches b ON b.id=s.batch
         WHERE b.state='prepared' AND s.subjects IS NOT NULL ORDER BY s.batch,s.event",
    )
    .fetch_all(&mut *db)
    .await?;
    for (batch, event, version, aliases) in rows {
        let Some(now) = extract::source::load(db, event, "UTC").await? else {
            continue;
        };
        if now.version == version || now.version_with(&serde_json::from_str(&aliases)?) != version {
            continue;
        }
        sqlx::query("UPDATE extraction_sources SET version=?,subjects=? WHERE batch=? AND event=?")
            .bind(&now.version)
            .bind(serde_json::to_string(&now.aliases)?)
            .bind(batch)
            .bind(event)
            .execute(&mut *db)
            .await?;
    }
    sqlx::query(
        "UPDATE extraction_sources SET subjects=NULL WHERE EXISTS(SELECT 1 FROM json_each(extraction_sources.subjects) s
          JOIN json_each(?) p ON p.value=s.value)",
    )
    .bind(family)
    .execute(db)
    .await?;
    Ok(())
}

/// Called once per forget, inside its transaction and after the person's own sources are erased. The rows it
/// leaves in `mention_cleanups` say which messages it cleaned.
pub(super) async fn scrub(db: &mut SqliteConnection, family: &str, watermark: i64) -> Result<()> {
    let people: Vec<String> = serde_json::from_str(family)?;
    let held = held(db, family).await?;
    let candidates: Vec<i64> = sqlx::query_scalar(
        "SELECT DISTINCT e.id FROM events e JOIN json_each(e.mentions) m
         WHERE json_extract(m.value,'$.original') IN(SELECT value FROM json_each(?1))
         OR (json_extract(m.value,'$.original') IS NULL AND json_extract(m.value,'$.assignment') IS NULL
          AND EXISTS(SELECT 1 FROM assignments s JOIN accounts a ON a.id=s.account_id
           WHERE s.original_person IN(SELECT value FROM json_each(?1))
           AND (a.id=json_extract(m.value,'$.account') OR a.native=json_extract(m.value,'$.native'))))
         ORDER BY e.id",
    )
    .bind(family)
    .fetch_all(&mut *db)
    .await?;
    let mut events = BTreeMap::new();
    for event in candidates {
        if let Some(names) = rewrite(db, event, &people, &held, watermark).await? {
            events.insert(event, names);
        }
    }
    let (sent, unconfirmed) = rewrite_sent(db, &people, &held, watermark).await?;
    let others = holders::others(db, &held).await?;
    holders::scrub_receipts(db, &held, &others).await?;
    rebind_extractions(db, family).await?;
    if events.is_empty() && sent.is_empty() && unconfirmed.is_empty() {
        return Ok(());
    }
    let messages = json_keys(&events)?;
    derived::reindex(db, &messages, &json_keys(&sent)?).await?;
    let mut shown = derived::readers(db, &events, &sent).await?;
    for (execution, names) in unconfirmed {
        shown.entry(execution).or_default().extend(names);
    }
    memories::scrub_memories(db, &events, &mut shown, &others).await?;
    // Requests, results and working notes made from the old text cannot be rewritten in place: they are
    // hashed, signed by a provider or still in flight. They go, as they do for an erased source.
    let list = json_keys(&shown)?;
    sqlx::query(
        "INSERT OR IGNORE INTO participation_mention_redactions SELECT value,?2 FROM json_each(?1)",
    )
    .bind(&list)
    .bind(watermark)
    .execute(&mut *db)
    .await?;
    source::redact_executions(db, &list).await?;
    derived::scrub_copies(db, &list, &messages).await?;
    // Quotes taken from what those executions read, not from the message itself.
    let quotes: Vec<(i64, String, String)> = sqlx::query_as(
        "SELECT id,quote,origin_execution FROM memory_evidence WHERE event IS NULL AND quote IS NOT NULL
         AND origin_execution IN(SELECT value FROM json_each(?)) ORDER BY id",
    )
    .bind(&list)
    .fetch_all(&mut *db)
    .await?;
    for (id, quote, execution) in quotes {
        sqlx::query("UPDATE OR REPLACE memory_evidence SET quote=? WHERE id=?")
            .bind(clean(&quote, &shown[&execution]))
            .bind(id)
            .execute(&mut *db)
            .await?;
    }
    Ok(())
}

/// A new message that names somebody already forgotten: sent before the forget, admitted after it.
pub(crate) struct Arrival {
    pub(crate) frame: Frame,
    pub(crate) mentions: Value,
    cleanups: Vec<Cleanup>,
}
impl Arrival {
    pub(crate) async fn note(&self, db: &mut SqliteConnection, event: i64) -> Result<()> {
        for cleanup in &self.cleanups {
            cleanup.note(db, event).await?;
        }
        Ok(())
    }
}

/// Clean a message before it is first stored, as each forget would have, in the order they happened.
pub(crate) async fn arrive(
    db: &mut SqliteConnection,
    frame: &Frame,
    mentions: &Value,
) -> Result<Option<Arrival>> {
    let families: Vec<(i64, String)> = sqlx::query_as(
        "SELECT p.watermark,p.members FROM person_forgets p WHERE p.watermark IN(
           SELECT f.watermark FROM forgotten_people f JOIN json_each(?) m
           WHERE json_extract(m.value,'$.original')=f.person
           OR (json_extract(m.value,'$.assignment') IS NULL AND EXISTS(
             SELECT 1 FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE s.original_person=f.person
             AND (a.id=json_extract(m.value,'$.account') OR a.native=json_extract(m.value,'$.native')))))
         ORDER BY p.watermark",
    )
    .bind(mentions.to_string())
    .fetch_all(&mut *db)
    .await?;
    if families.is_empty() {
        return Ok(None);
    }
    let place: (String, String) =
        sqlx::query_as("SELECT platform,namespace FROM accounts WHERE id=?")
            .bind(&frame.account)
            .fetch_one(&mut *db)
            .await?;
    let rows = mentions.as_array().cloned().unwrap_or_default();
    let mut mentions = Mentions::new(rows, place, frame.occurred, frame.observed);
    let mut frame = frame.clone();
    let mut cleanups = Vec::new();
    for (watermark, members) in families {
        let people: Vec<String> = serde_json::from_str(&members)?;
        let held = held(db, &members).await?;
        if let Some((cleanup, _)) = mentions.clean(&mut frame, &people, &held, watermark) {
            cleanups.push(cleanup);
        }
    }
    Ok((!cleanups.is_empty()).then(|| Arrival {
        frame,
        mentions: json!(mentions.rows),
        cleanups,
    }))
}

/// What each forget took out of one stored message: which of its mentions, and the names.
async fn taken(db: &mut SqliteConnection, event: i64) -> Result<Vec<(BTreeSet<usize>, Names)>> {
    let cleanups: Vec<(String, String, String)> = sqlx::query_as(
        "SELECT c.mentions,c.stages,p.members FROM mention_cleanups c JOIN person_forgets p USING(watermark)
         WHERE c.event=? ORDER BY c.watermark",
    )
    .bind(event)
    .fetch_all(&mut *db)
    .await?;
    let mut taken = Vec::new();
    for (hits, stage, members) in cleanups {
        let mut names: Names = serde_json::from_str(&members)?;
        names.extend(
            stages(db, "s.id", &stage)
                .await?
                .into_iter()
                .map(|h| h.native),
        );
        taken.push((serde_json::from_str(&hits)?, names));
    }
    Ok(taken)
}

/// The platform can deliver the same message again after the forget. Repeat on the arriving copy what was
/// done to the stored one, so that it still compares equal.
pub(crate) async fn replay(
    db: &mut SqliteConnection,
    event: i64,
    frame: &mut Frame,
) -> Result<bool> {
    let taken = taken(db, event).await?;
    let any = !taken.is_empty();
    for (hits, mut names) in taken {
        redact(frame, &hits, &mut names);
    }
    Ok(any)
}

/// A transcript of a message's speech, written after the message was cleaned, without the same names.
pub(crate) async fn transcript(
    db: &mut SqliteConnection,
    event: i64,
    text: &str,
) -> Result<String> {
    let names: Names = taken(db, event)
        .await?
        .into_iter()
        .flat_map(|(_, names)| names)
        .collect();
    Ok(clean(text, &names))
}
