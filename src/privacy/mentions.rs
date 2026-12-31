//! Another person's message stays when somebody it mentions is forgotten; the number it held does not.
//! A message is touched only when one of its mentions belongs to the forgotten person at the time it
//! was sent, so a number later given to somebody else keeps that person's mentions.
//!
//! Each cleaned message keeps one `mention_cleanups` row per forget: which of its mentions were the
//! person's and which of their accounts' numbers left the text. A redelivery is compared by that row, never
//! by who holds the number by then, and what was made from the message is cleaned by the same numbers.
mod derived;
mod due;
mod holders;
mod memories;
mod text;

use super::source;
use crate::{
    Result,
    ingress::admit::{Frame, ReplySnapshot, Segment},
    memory::{evidence, extract},
};
pub(super) use due::{Due, due};
use holders::{Held, held, stages};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, BTreeSet};
use text::{MARKER, Names, annotate, clean, redact, redact_sent};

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
    /// A forget can meet a message again, after an upgrade brought more of them: what it took then stays recorded.
    async fn note(&self, db: &mut SqliteConnection, event: i64) -> Result<()> {
        sqlx::query(
            "INSERT INTO mention_cleanups(event,watermark,mentions,stages) VALUES(?,?,?,?)
             ON CONFLICT(event,watermark) DO UPDATE SET
              mentions=(SELECT json_group_array(value) FROM (SELECT value FROM json_each(mention_cleanups.mentions)
               UNION SELECT value FROM json_each(excluded.mentions))),
              stages=(SELECT json_group_array(value) FROM (SELECT value FROM json_each(mention_cleanups.stages)
               UNION SELECT value FROM json_each(excluded.stages)))",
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
                // One already cleaned names nobody, even when an account is called what the marker says.
                row["assignment"].is_null()
                    && row["native"] != MARKER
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
        // Upstream `_forget_quote_snapshot`: the words of a quoted message that is not stored go with who wrote it.
        let quoted = unquote(frame, |author| theirs.iter().any(|h| h.native == author));
        let id = serde_json::to_value(&frame.segments).is_ok_and(|parts| typed(&parts, people));
        if hits.is_empty() && !quoted && !id {
            return None;
        }
        // A mention resolved to the person by itself says which of their accounts it named.
        let named = |h: &Held| {
            h.platform == self.platform
                && h.namespace == self.namespace
                && hits.iter().any(|n| {
                    self.rows[*n]["native"] == h.native.as_str()
                        || self.rows[*n]["account"] == h.account.as_str()
                })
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

/// Take the words of a quote away when these people wrote them, and keep its attachments, as upstream does. Says
/// whether there were any.
fn unquote(frame: &mut Frame, theirs: impl Fn(&str) -> bool) -> bool {
    let mut found = false;
    for segment in &mut frame.segments {
        if let Segment::Reply { snapshot, .. } = segment
            && snapshot
                .as_ref()
                .and_then(|quote| quote.author.as_deref())
                .is_some_and(&theirs)
        {
            *snapshot = snapshot
                .take()
                .filter(|quote| !quote.media.is_empty())
                .map(|quote| ReplySnapshot {
                    text: String::new(),
                    segments: vec![],
                    attachments: vec![],
                    author: None,
                    ..quote
                });
            found = true;
        }
    }
    found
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
        if let Segment::Media {
            reference, sticker, ..
        } = segment
        {
            if let Some(sticker) = sticker {
                sqlx::query(
                    "UPDATE sticker_sources SET summary=? WHERE event=? AND summary!=''
                     AND slot=(SELECT slot FROM media_sources WHERE event=sticker_sources.event AND segment=?)",
                )
                .bind(&sticker.summary)
                .bind(event)
                .bind(i64::try_from(position)?)
                .execute(&mut *db)
                .await?;
            }
            sqlx::query("UPDATE media_sources SET origin=? WHERE event=? AND segment=? AND origin IS NOT NULL AND origin!=?")
                .bind(reference)
                .bind(event)
                .bind(i64::try_from(position)?)
                .bind(reference)
                .execute(&mut *db)
                .await?;
        }
    }
    sqlx::query(
        "UPDATE media_sources SET origin=q.origin FROM quoted_media q
         WHERE media_sources.event=?1 AND q.event=?1 AND q.slot=media_sources.slot AND media_sources.origin IS NOT NULL",
    )
    .bind(event)
    .execute(&mut *db)
    .await?;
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
        requote(
            db,
            event,
            id,
            &clean(&quote, &names),
            version,
            current.contains(&id),
        )
        .await?;
    }
    Ok(Some(names))
}

/// Store a cleaned quote. One that `belongs` to the message is bound to the message as it is now.
async fn requote(
    db: &mut SqliteConnection,
    event: i64,
    id: i64,
    quote: &str,
    version: String,
    belongs: bool,
) -> Result<()> {
    let version = if belongs {
        evidence::event_proof(db, event, quote)
            .await
            .map_or(version, |proof| proof.version)
    } else {
        version
    };
    sqlx::query("UPDATE OR REPLACE memory_evidence SET quote=?,source_version=? WHERE id=?")
        .bind(quote)
        .bind(version)
        .bind(id)
        .execute(db)
        .await?;
    Ok(())
}

type Sent = (
    i64,
    String,
    String,
    String,
    Option<i64>,
    Option<i64>,
    String,
    String,
);

type Planned = (i64, String, String, Option<i64>, String, String);

/// Whether a person's ID stands in the message as text. Upstream's `_privacy_json_match` looks for it anywhere in the
/// segments; a message found by it loses the numbers they held then as well, one that only has a number does not.
fn typed(message: &Value, people: &[String]) -> bool {
    let message = message.to_string();
    people.iter().any(|person| message.contains(person))
}

/// Yuki's own messages that mention the person: the retained delivery and its planned part. A number in one is
/// whoever held it when the message was composed; an older part does not say when, so its receipt stands in. One
/// whose event was just cleaned is cleaned by the same names. Returns the deliveries, and apart from them the
/// executions whose message has no receipt.
async fn rewrite_sent(
    db: &mut SqliteConnection,
    (people, held): (&[String], &[Held]),
    watermark: i64,
    due: &Due,
    events: &BTreeMap<i64, Names>,
) -> Result<(BTreeSet<i64>, BTreeSet<String>)> {
    let theirs = |platform: &str, namespace: &str, at| -> Vec<&Held> {
        held.iter()
            .filter(|h| h.at(platform, namespace, at))
            .collect()
    };
    let natives = |theirs: &[&Held]| -> Names { theirs.iter().map(|h| h.native.clone()).collect() };
    let rows: Vec<Sent> = sqlx::query_as(
        "SELECT o.id,o.namespace,o.child,o.body,o.echo_event,coalesce(p.planned_at,o.observed_at),a.platform,a.namespace
         FROM social_outbound o JOIN assignments b ON b.id=o.stage JOIN accounts a ON a.id=b.account_id
         LEFT JOIN social_parts p ON p.namespace=o.namespace AND p.child=o.child
         WHERE o.id IN(SELECT value FROM json_each(?)) ORDER BY o.id",
    )
    .bind(serde_json::to_string(&due.sent)?)
    .fetch_all(&mut *db)
    .await?;
    let mut changed = BTreeSet::new();
    for (id, execution, child, body, echo, at, platform, namespace) in rows {
        let mut body: Value = serde_json::from_str(&body)?;
        let theirs = theirs(&platform, &namespace, at);
        let mut names = natives(&theirs);
        let echoed = echo.and_then(|event| events.get(&event));
        names.extend(echoed.into_iter().flatten().chain(people).cloned());
        let known = echoed.is_some() || typed(&body, people);
        if !redact_sent(&mut body, &names, known) {
            continue;
        }
        let body = body.to_string();
        sqlx::query("UPDATE social_outbound SET body=? WHERE id=?")
            .bind(&body)
            .bind(id)
            .execute(&mut *db)
            .await?;
        // The receipt of the send names whom it mentioned.
        sqlx::query(
            "UPDATE operations SET result=json_remove(result,'$.mentioned_accounts') WHERE namespace=?1 AND json_valid(result)
             AND operation_id=(SELECT operation_id FROM social_parts WHERE namespace=?1 AND child=?2)",
        )
        .bind(&execution)
        .bind(&child)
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
        changed.insert(id);
    }
    let rows: Vec<Planned> = sqlx::query_as(
        "SELECT p.rowid,p.namespace,p.params,p.planned_at,a.platform,a.namespace FROM social_parts p
         JOIN social_plans l ON l.namespace=p.namespace AND l.operation_id=p.operation_id
         JOIN assignments b ON b.id=l.stage JOIN accounts a ON a.id=b.account_id
         WHERE NOT EXISTS(SELECT 1 FROM social_outbound o WHERE o.namespace=p.namespace AND o.child=p.child)
         AND p.rowid IN(SELECT value FROM json_each(?))",
    )
    .bind(serde_json::to_string(&due.parts)?)
    .fetch_all(&mut *db)
    .await?;
    let mut unconfirmed = BTreeSet::new();
    for (part, execution, params, at, platform, namespace) in rows {
        let mut params: Value = serde_json::from_str(&params)?;
        let mut names = natives(&theirs(&platform, &namespace, at));
        names.extend(people.iter().cloned());
        let typed = typed(&params, people);
        if redact_sent(&mut params, &names, typed) {
            // One on its way is kept once it is confirmed, without the person.
            sqlx::query(
                "UPDATE social_parts SET params=? WHERE rowid=? AND EXISTS(SELECT 1 FROM kept_in_flight k
                  WHERE k.namespace=social_parts.namespace AND k.child=social_parts.child)",
            )
            .bind(params.to_string())
            .bind(part)
            .execute(&mut *db)
            .await?;
            unconfirmed.insert(execution);
        }
    }
    Ok((changed, unconfirmed))
}

/// An extraction keeps the names each member of the group went by, which its request never carried. Take the
/// person out of them, and nothing else: a name that is another member's alone from now on was not when the
/// request was made. The batch stays bound to the same messages, so that one already paid for is saved and one
/// waiting to be sent does not stop the group.
async fn rebind_extractions(db: &mut SqliteConnection, people: &[String]) -> Result<()> {
    let rows: Vec<(String, i64, String, String)> = sqlx::query_as(
        "SELECT s.batch,s.event,s.version,s.subjects FROM extraction_sources s JOIN extraction_batches b ON b.id=s.batch
         WHERE b.state='prepared' AND s.subjects IS NOT NULL ORDER BY s.batch,s.event",
    )
    .fetch_all(&mut *db)
    .await?;
    for (batch, event, version, aliases) in rows {
        let aliases: BTreeMap<String, String> = serde_json::from_str(&aliases)?;
        let mut kept = aliases.clone();
        kept.retain(|_, person| !people.contains(person));
        if kept.len() == aliases.len() {
            continue;
        }
        let Some(now) = extract::source::load(db, event, "UTC").await? else {
            continue;
        };
        if now.version_with(&aliases) != version {
            continue;
        }
        sqlx::query("UPDATE extraction_sources SET version=?,subjects=? WHERE batch=? AND event=?")
            .bind(now.version_with(&kept))
            .bind(serde_json::to_string(&kept)?)
            .bind(batch)
            .bind(event)
            .execute(&mut *db)
            .await?;
    }
    sqlx::query(
        "UPDATE extraction_sources SET subjects=NULL WHERE EXISTS(SELECT 1 FROM json_each(extraction_sources.subjects) s
          JOIN json_each(?) p ON p.value=s.value)",
    )
    .bind(serde_json::to_string(people)?)
    .execute(db)
    .await?;
    Ok(())
}

/// An upgrade can bring a quote of a message this forget had already cleaned, in the words it had before.
async fn requote_earlier(db: &mut SqliteConnection, earlier: &BTreeSet<i64>) -> Result<()> {
    let quotes: Vec<(i64, i64, String, String)> = sqlx::query_as(
        "SELECT event,id,quote,source_version FROM memory_evidence WHERE quote IS NOT NULL
         AND event IN(SELECT value FROM json_each(?)) ORDER BY id",
    )
    .bind(serde_json::to_string(earlier)?)
    .fetch_all(&mut *db)
    .await?;
    for (event, id, quote, version) in quotes {
        let kept = clean(&quote, &names_taken(db, event).await?);
        if kept != quote {
            requote(db, event, id, &kept, version, true).await?;
        }
    }
    Ok(())
}

/// Take these mentions out of a message that is not stored yet, with the names they went by in it: somebody whom
/// an earlier installation forgot, but whose name it left standing. `rows` are the mentions as admission keeps them.
pub(crate) fn withhold(
    frame: &mut Frame,
    rows: &mut [Value],
    hits: &BTreeSet<usize>,
    mut names: BTreeSet<String>,
) {
    names.retain(|name| !name.trim().is_empty() && name != MARKER);
    redact(frame, hits, &mut names);
    annotate(rows, frame, hits);
}

/// The same for words that were written from such a message.
pub(crate) fn withheld(text: &str, names: &BTreeSet<String>) -> String {
    clean(text, names)
}

/// What stands in a text for somebody who was forgotten. Upstream writes the same words.
pub(crate) const FORGOTTEN: &str = MARKER;

/// Called once per forget, inside its transaction and after the person's own sources are erased, and again after
/// an upgrade took over more messages. The rows it leaves in `mention_cleanups` say which messages it cleaned.
/// What it finds already clean stays as it is, and so does whoever read it since.
pub(super) async fn scrub(
    db: &mut SqliteConnection,
    family: &str,
    watermark: i64,
    due: &Due,
) -> Result<()> {
    let people: Vec<String> = serde_json::from_str(family)?;
    let held = held(db, family).await?;
    let cleaned: Vec<i64> =
        sqlx::query_scalar("SELECT event FROM mention_cleanups WHERE watermark=?")
            .bind(watermark)
            .fetch_all(&mut *db)
            .await?;
    let earlier: BTreeSet<i64> = cleaned.into_iter().collect();
    let mut names: Names = held
        .iter()
        .map(|h| h.native.clone())
        .chain(people.iter().cloned())
        .collect();
    let mut events = BTreeMap::new();
    for &event in &due.events {
        if let Some(taken) = rewrite(db, event, &people, &held, watermark).await? {
            names.extend(taken.iter().cloned());
            events.insert(event, taken);
        }
    }
    let (sent, unconfirmed) = rewrite_sent(db, (&people, &held), watermark, due, &events).await?;
    let others = holders::others(db, &held).await?;
    holders::scrub_receipts(db, &held, &others).await?;
    rebind_extractions(db, &people).await?;
    if earlier.is_empty() && events.is_empty() && sent.is_empty() && unconfirmed.is_empty() {
        return Ok(());
    }
    requote_earlier(db, &earlier).await?;
    let recorded: Vec<String> = sqlx::query_scalar(
        "SELECT execution FROM participation_mention_redactions WHERE watermark=?",
    )
    .bind(watermark)
    .fetch_all(&mut *db)
    .await?;
    let messages = serde_json::to_string(&events.keys().collect::<Vec<_>>())?;
    let sent = serde_json::to_string(&sent)?;
    derived::reindex(db, &messages, &sent).await?;
    let mut shown = derived::readers(db, &messages, &sent).await?;
    shown.extend(unconfirmed);
    let reach = memories::Reach {
        messages: serde_json::to_string(
            &earlier.iter().chain(events.keys()).collect::<BTreeSet<_>>(),
        )?,
        recorded: recorded.into_iter().collect(),
        again: !earlier.is_empty(),
        names: &names,
    };
    memories::scrub_memories(db, &reach, &mut shown).await?;
    // Requests, results and working notes made from the old text cannot be rewritten in place: they are
    // hashed, signed by a provider or still in flight. They go, as they do for an erased source. The rows an
    // upgrade made to stand for a turn of Python Yuki never held any.
    let live: Vec<String> = sqlx::query_scalar(
        "SELECT x.id FROM json_each(?) s JOIN executions x ON x.id=s.value
         WHERE coalesce(x.origin,'') NOT GLOB 'python-upgrade:*'",
    )
    .bind(serde_json::to_string(&shown)?)
    .fetch_all(&mut *db)
    .await?;
    let list = serde_json::to_string(&live)?;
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
    let quotes: Vec<(i64, String)> = sqlx::query_as(
        "SELECT id,quote FROM memory_evidence WHERE event IS NULL AND quote IS NOT NULL
         AND origin_execution IN(SELECT value FROM json_each(?)) ORDER BY id",
    )
    .bind(&list)
    .fetch_all(&mut *db)
    .await?;
    for (id, quote) in quotes {
        sqlx::query("UPDATE OR REPLACE memory_evidence SET quote=? WHERE id=?")
            .bind(clean(&quote, &names))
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
    let quoted: Vec<&str> = frame
        .segments
        .iter()
        .filter_map(|segment| match segment {
            Segment::Reply {
                snapshot: Some(quote),
                ..
            } => quote.author.as_deref(),
            _ => None,
        })
        .collect();
    let families: Vec<(i64, String)> = sqlx::query_as(
        "SELECT p.watermark,p.members FROM person_forgets p WHERE p.watermark IN(
           SELECT f.watermark FROM forgotten_people f JOIN json_each(?) m
           WHERE json_extract(m.value,'$.original')=f.person
           OR (json_extract(m.value,'$.assignment') IS NULL AND EXISTS(
             SELECT 1 FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE s.original_person=f.person
             AND (a.id=json_extract(m.value,'$.account') OR a.native=json_extract(m.value,'$.native'))))
           UNION SELECT f.watermark FROM forgotten_people f JOIN assignments s ON s.original_person=f.person
            JOIN accounts a ON a.id=s.account_id WHERE a.native IN(SELECT value FROM json_each(?)))
         ORDER BY p.watermark",
    )
    .bind(mentions.to_string())
    .bind(serde_json::to_string(&quoted)?)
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

/// What one forget took out of one stored message: which of its mentions, the accounts they stood on, and the names.
struct Taken {
    hits: BTreeSet<usize>,
    stages: Vec<Held>,
    names: Names,
}
impl Taken {
    /// Whether this message still names the person where the stored one did.
    fn named_in(&self, frame: &Frame) -> bool {
        let mentions: Vec<_> = frame
            .segments
            .iter()
            .filter_map(|segment| match segment {
                Segment::Mention {
                    account, native, ..
                } => Some((account.as_ref(), native.as_ref())),
                _ => None,
            })
            .collect();
        self.hits.iter().all(|n| {
            mentions.get(*n).is_some_and(|(account, native)| {
                self.stages.iter().any(|h| match account {
                    Some(account) => **account == h.account,
                    None => native.is_some_and(|native| *native == h.native),
                })
            })
        })
    }
}

async fn taken(db: &mut SqliteConnection, event: i64) -> Result<Vec<Taken>> {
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
        let stages = stages(db, "s.id", &stage).await?;
        names.extend(stages.iter().map(|h| h.native.clone()));
        taken.push(Taken {
            hits: serde_json::from_str(&hits)?,
            stages,
            names,
        });
    }
    Ok(taken)
}

async fn names_taken(db: &mut SqliteConnection, event: i64) -> Result<Names> {
    Ok(taken(db, event)
        .await?
        .into_iter()
        .flat_map(|taken| taken.names)
        .collect())
}

/// The platform can deliver the same message again after the forget. Repeat on the arriving copy what was
/// done to the stored one, so that it still compares equal. One that names somebody else there is another
/// message: it is left as it came, and the comparison refuses it.
pub(crate) async fn replay(
    db: &mut SqliteConnection,
    event: i64,
    frame: &mut Frame,
) -> Result<bool> {
    let taken = taken(db, event).await?;
    if taken.is_empty() || !taken.iter().all(|taken| taken.named_in(frame)) {
        return Ok(false);
    }
    for Taken {
        hits, mut names, ..
    } in taken
    {
        unquote(frame, |author| names.contains(author));
        redact(frame, &hits, &mut names);
    }
    Ok(true)
}

/// A transcript of a message's speech, written after the message was cleaned, without the same names.
pub(crate) async fn transcript(
    db: &mut SqliteConnection,
    event: i64,
    text: &str,
) -> Result<String> {
    Ok(clean(text, &names_taken(db, event).await?))
}

#[cfg(test)]
mod tests;
