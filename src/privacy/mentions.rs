//! Another person's message stays when somebody it mentions is forgotten; the number it held does not.
//! A message is touched only when one of its mentions belongs to the forgotten person at the time it
//! was sent, so a number later given to somebody else keeps that person's mentions.
use super::source;
use crate::{
    Result,
    ingress::admit::{Frame, Segment},
    memory::evidence,
};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, BTreeSet};

const MARKER: &str = "[已删除用户]";

fn word(c: char) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, '_' | '-')
}

/// Byte ranges where a whole name stands, the longest name first. A name inside a longer number or
/// word is not one.
fn find(text: &str, names: &BTreeSet<String>) -> Vec<(usize, usize)> {
    let mut found = Vec::new();
    let mut before = None;
    let mut at = 0;
    while let Some(next) = text[at..].chars().next() {
        let hit = names
            .iter()
            .filter(|name| !name.is_empty() && !before.is_some_and(word))
            .filter(|name| {
                text[at..]
                    .strip_prefix(name.as_str())
                    .is_some_and(|rest| !rest.chars().next().is_some_and(word))
            })
            .map(String::len)
            .max();
        let end = at + hit.unwrap_or(next.len_utf8());
        if hit.is_some() {
            found.push((at, end));
        }
        before = text[..end].chars().next_back();
        at = end;
    }
    found
}

fn replaced(text: &str, found: &[(usize, usize)]) -> String {
    let mut output = String::with_capacity(text.len());
    let mut last = 0;
    for &(start, end) in found {
        output.push_str(&text[last..start]);
        output.push_str(MARKER);
        last = end;
    }
    output.push_str(&text[last..]);
    output
}

fn clean(text: &str, names: &BTreeSet<String>) -> String {
    replaced(text, &find(text, names))
}

/// Mention spans count Unicode scalars, not bytes.
fn scalars(text: &str, found: &[(usize, usize)], base: usize) -> Vec<(usize, usize)> {
    found
        .iter()
        .map(|&(start, end)| {
            let first = base + text[..start].chars().count();
            (first, first + text[start..end].chars().count())
        })
        .collect()
}

/// Where a scalar offset lands after the edits. An offset inside a replaced name moves to the
/// marker's near edge.
fn moved(at: usize, edits: &[(usize, usize)], end: bool) -> usize {
    let width = MARKER.chars().count();
    let mut output = 0_usize;
    let mut last = 0;
    for &(start, stop) in edits {
        if start >= at {
            break;
        }
        output += start - last;
        if stop > at {
            return if end { output + width } else { output };
        }
        output += width;
        last = stop;
    }
    output.saturating_add(at - last)
}

/// Take the forgotten person out of one frame. `hits` numbers its mention segments in order; `names`
/// gains the numbers those mentions carried.
fn redact(frame: &mut Frame, hits: &BTreeSet<usize>, names: &mut BTreeSet<String>) {
    let carried = frame
        .segments
        .iter()
        .filter_map(|segment| match segment {
            Segment::Mention { native, .. } => Some(native),
            _ => None,
        })
        .enumerate()
        .filter(|(n, _)| hits.contains(n))
        .filter_map(|(_, native)| native.clone())
        .filter(|native| native != "all" && native != MARKER);
    names.extend(carried);
    let mut edits = Vec::new();
    let mut length = 0;
    let own_text = frame.text.is_some();
    if let Some(text) = &mut frame.text {
        let found = find(text, names);
        edits = scalars(text, &found, 0);
        *text = replaced(text, &found);
    }
    // Without its own text the message reads as its text segments joined, and spans count in that.
    for segment in &mut frame.segments {
        if let Segment::Text { text } = segment {
            let found = find(text, names);
            if !own_text {
                edits.extend(scalars(text, &found, length));
                length += text.chars().count();
            }
            *text = replaced(text, &found);
        }
    }
    let mut mention = 0;
    for segment in &mut frame.segments {
        match segment {
            Segment::Mention {
                account,
                native,
                label,
                span,
            } => {
                if hits.contains(&mention) {
                    *account = None;
                    *native = Some(MARKER.into());
                    *label = MARKER.into();
                } else {
                    *label = clean(label, names);
                }
                if let Some(span) = span {
                    span.start = moved(span.start, &edits, false);
                    span.end = moved(span.end, &edits, true);
                }
                mention += 1;
            }
            Segment::Media { reference, .. } => *reference = clean(reference, names),
            Segment::Reply {
                snapshot: Some(snapshot),
                ..
            } => {
                snapshot.text = clean(&snapshot.text, names);
                for item in snapshot
                    .segments
                    .iter_mut()
                    .chain(&mut snapshot.attachments)
                {
                    *item = clean(item, names);
                }
            }
            _ => {}
        }
    }
}

/// The mentions column repeats each mention segment in order. The forgotten Person ID stays: it is the
/// tombstone that keeps plugins from reading this event again (`participation_erased_mentions`).
fn annotate(rows: &mut [Value], frame: &Frame, hits: &BTreeSet<usize>) {
    let segments = frame.segments.iter().filter_map(|segment| match segment {
        Segment::Mention { label, span, .. } => Some((label, span)),
        _ => None,
    });
    for (n, (row, (label, span))) in rows.iter_mut().zip(segments).enumerate() {
        if hits.contains(&n) {
            row["native"] = json!(MARKER);
            row["account"] = Value::Null;
            row["assignment"] = Value::Null;
        }
        row["label"] = json!(label);
        if let Some(span) = span {
            row["text_start"] = json!(span.start);
            row["text_end"] = json!(span.end);
        }
    }
}

/// Parsed JSON, so that a number written as a number goes too and the rest stays valid.
fn redact_json(value: &mut Value, names: &BTreeSet<String>) {
    match value {
        Value::String(text) => *text = clean(text, names),
        Value::Number(number) if names.contains(&number.to_string()) => *value = json!(MARKER),
        Value::Array(items) => items.iter_mut().for_each(|item| redact_json(item, names)),
        Value::Object(fields) => {
            *fields = std::mem::take(fields)
                .into_iter()
                .map(|(key, mut item)| {
                    redact_json(&mut item, names);
                    (clean(&key, names), item)
                })
                .collect();
        }
        _ => {}
    }
}

/// One stage in which a forgotten person held an account.
struct Held {
    platform: String,
    namespace: String,
    native: String,
    account: String,
    from: Option<i64>,
    until: Option<i64>,
    /// Nobody else ever held it, so no time is needed to tell whose it was.
    only: bool,
}
impl Held {
    fn at(&self, platform: &str, namespace: &str, at: Option<i64>) -> bool {
        self.platform == platform
            && self.namespace == namespace
            && match at {
                Some(at) => {
                    self.from.is_none_or(|from| at >= from)
                        && self.until.is_none_or(|until| at < until)
                }
                None => self.only,
            }
    }
}

type Stage = (
    String,
    String,
    String,
    String,
    Option<i64>,
    Option<i64>,
    bool,
);
type Sent = (i64, String, String, String, Option<i64>, String, String);

async fn held(db: &mut SqliteConnection, people: &str) -> Result<Vec<Held>> {
    // The first holder's unknown start is unbounded; a later holder's is when it was first seen.
    let rows: Vec<Stage> = sqlx::query_as(
        "SELECT a.platform,a.namespace,a.native,a.id,
           CASE WHEN s.previous IS NULL THEN s.started_at ELSE coalesce(s.started_at,s.first_observed) END,
           s.ended_at,(SELECT count(*) FROM assignments every WHERE every.account_id=a.id)=1
         FROM assignments s JOIN accounts a ON a.id=s.account_id
         WHERE s.original_person IN(SELECT value FROM json_each(?)) ORDER BY s.id",
    )
    .bind(people)
    .fetch_all(db)
    .await?;
    Ok(rows
        .into_iter()
        .map(
            |(platform, namespace, native, account, from, until, only)| Held {
                platform,
                namespace,
                native,
                account,
                from,
                until,
                only,
            },
        )
        .collect())
}

struct Stored {
    envelope: String,
    rows: Vec<Value>,
    platform: String,
    namespace: String,
    at: i64,
}

async fn stored(db: &mut SqliteConnection, event: i64) -> Result<Stored> {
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
    .fetch_one(db)
    .await?;
    Ok(Stored {
        envelope,
        rows: serde_json::from_str(&mentions)?,
        platform,
        namespace,
        // The clock `assignment::resolve` attributed the mention by.
        at: occurred.filter(|at| *at <= observed).unwrap_or(observed),
    })
}

impl Stored {
    fn names(&self, people: &[String], held: &[Held]) -> BTreeSet<String> {
        held.iter()
            .filter(|h| h.at(&self.platform, &self.namespace, Some(self.at)))
            .map(|h| h.native.clone())
            .chain(people.iter().cloned())
            .collect()
    }

    /// The mentions of these people. One that admission could not attribute is theirs when they held
    /// the account at that time.
    fn hits(&self, people: &[String], held: &[Held]) -> BTreeSet<usize> {
        self.rows
            .iter()
            .enumerate()
            .filter(|(_, row)| {
                if let Some(original) = row["original"].as_str() {
                    return people.iter().any(|person| person == original);
                }
                row["assignment"].is_null()
                    && held.iter().any(|h| {
                        h.at(&self.platform, &self.namespace, Some(self.at))
                            && match row["account"].as_str() {
                                Some(account) => account == h.account,
                                None => row["native"].as_str() == Some(&h.native),
                            }
                    })
            })
            .map(|(n, _)| n)
            .collect()
    }
}

/// Rewrite one stored message with everything kept beside its text. Returns the names it went by, or
/// nothing when no mention in it is theirs.
async fn rewrite(
    db: &mut SqliteConnection,
    event: i64,
    people: &[String],
    held: &[Held],
) -> Result<Option<BTreeSet<String>>> {
    let mut old = stored(db, event).await?;
    let hits = old.hits(people, held);
    if hits.is_empty() {
        return Ok(None);
    }
    let mut names = old.names(people, held);
    let mut frame: Frame = serde_json::from_str(&old.envelope)?;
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
    redact(&mut frame, &hits, &mut names);
    annotate(&mut old.rows, &frame, &hits);
    sqlx::query("UPDATE events SET envelope=?,mentions=? WHERE id=?")
        .bind(serde_json::to_string(&frame)?)
        .bind(serde_json::to_string(&old.rows)?)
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

/// Yuki's own sent messages that mention the person: the retained delivery and its planned part.
async fn rewrite_sent(
    db: &mut SqliteConnection,
    people: &[String],
    held: &[Held],
) -> Result<BTreeMap<i64, BTreeSet<String>>> {
    let numbers: BTreeSet<&str> = held.iter().map(|h| h.native.as_str()).collect();
    let rows: Vec<Sent> = sqlx::query_as(
        "SELECT o.id,o.namespace,o.child,o.body,o.observed_at,a.platform,a.namespace
         FROM social_outbound o JOIN assignments b ON b.id=o.stage JOIN accounts a ON a.id=b.account_id
         WHERE EXISTS(SELECT 1 FROM json_each(?) n WHERE instr(o.body,n.value)>0) ORDER BY o.id",
    )
    .bind(serde_json::to_string(&numbers)?)
    .fetch_all(&mut *db)
    .await?;
    let mut changed = BTreeMap::new();
    for (id, execution, child, body, at, platform, namespace) in rows {
        let mut body: Value = serde_json::from_str(&body)?;
        let mut names: BTreeSet<String> = held
            .iter()
            .filter(|h| h.at(&platform, &namespace, at))
            .map(|h| h.native.clone())
            .collect();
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
        names.extend(people.iter().cloned());
        changed.insert(id, names);
    }
    Ok(changed)
}

/// Whether this OneBot message mentions one of the names; if it does, they are out of its segments. The
/// address it was sent to is not part of the message.
fn redact_sent(body: &mut Value, names: &BTreeSet<String>) -> bool {
    let Some(parts) = body["message"].as_array_mut() else {
        return false;
    };
    let named = |part: &Value| {
        let target = &part["data"]["qq"];
        part["type"] == "at"
            && target
                .as_str()
                .map(str::to_owned)
                .or_else(|| target.as_u64().map(|n| n.to_string()))
                .is_some_and(|n| names.contains(&n))
    };
    if !parts.iter().any(named) {
        return false;
    }
    for part in parts {
        if named(part) {
            part["data"] = json!({"qq":MARKER});
        } else if part["type"] != "at"
            && part["type"] != "reply"
            && let Some(data) = part.get_mut("data")
        {
            redact_json(data, names);
        }
    }
    true
}

/// Called once per forget, inside its transaction and after the person's own sources are erased.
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
    let mut events = Vec::new();
    let mut names = BTreeSet::new();
    for event in candidates {
        if let Some(found) = rewrite(db, event, &people, &held).await? {
            events.push(event);
            names.extend(found);
        }
    }
    let sent = rewrite_sent(db, &people, &held).await?;
    names.extend(sent.values().flatten().cloned());
    scrub_receipts(db, &held).await?;
    if events.is_empty() && sent.is_empty() {
        return Ok(());
    }
    let events = serde_json::to_string(&events)?;
    let sent = serde_json::to_string(&sent.keys().collect::<Vec<_>>())?;
    reindex(db, &events, &sent).await?;
    // Requests, results and working notes made from the old text cannot be rewritten in place: they are
    // hashed, signed by a provider or still in flight. They go, as they do for an erased source.
    let shown: Vec<String> = sqlx::query_scalar(
        "WITH RECURSIVE shown(execution) AS (
           SELECT id FROM executions WHERE source IN(SELECT value FROM json_each(?1))
           UNION SELECT execution FROM main_dependencies WHERE event IN(SELECT value FROM json_each(?1))
           UNION SELECT execution FROM main_inputs WHERE event IN(SELECT value FROM json_each(?1))
           UNION SELECT namespace FROM social_outbound WHERE id IN(SELECT value FROM json_each(?2))
           UNION SELECT child.id FROM shown s JOIN main_origins o ON o.parent=s.execution
             JOIN executions child ON child.origin=o.ref
         ) SELECT execution FROM shown ORDER BY execution",
    )
    .bind(&events)
    .bind(&sent)
    .fetch_all(&mut *db)
    .await?;
    let shown = serde_json::to_string(&shown)?;
    sqlx::query(
        "INSERT OR IGNORE INTO participation_mention_redactions SELECT value,?2 FROM json_each(?1)",
    )
    .bind(&shown)
    .bind(watermark)
    .execute(&mut *db)
    .await?;
    source::redact_executions(db, &shown).await?;
    scrub_copies(db, &shown, &events).await?;
    // Quotes taken from what those executions read, not from the message itself.
    let quotes: Vec<(i64, String)> = sqlx::query_as(
        "SELECT id,quote FROM memory_evidence WHERE event IS NULL AND quote IS NOT NULL
         AND origin_execution IN(SELECT value FROM json_each(?)) ORDER BY id",
    )
    .bind(&shown)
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

/// A new revision rebuilds the search index and closes every Compact made from the old text.
async fn reindex(db: &mut SqliteConnection, events: &str, sent: &str) -> Result<()> {
    let items: Vec<i64> = sqlx::query_scalar(
        "SELECT id FROM history_items WHERE source_event IN(SELECT value FROM json_each(?1))
         OR outbound IN(SELECT value FROM json_each(?2)) ORDER BY id",
    )
    .bind(events)
    .bind(sent)
    .fetch_all(&mut *db)
    .await?;
    let items = serde_json::to_string(&items)?;
    for statement in [
        "DELETE FROM history_fields WHERE item IN(SELECT value FROM json_each(?1))",
        "DELETE FROM history_fts WHERE rowid IN(SELECT value FROM json_each(?1))",
        "UPDATE history_items SET revision=revision+1 WHERE visible AND id IN(SELECT value FROM json_each(?1))",
        "UPDATE history_anchor_rows SET projection=NULL WHERE item IN(SELECT value FROM json_each(?1))",
        "UPDATE history_public_rows SET body=NULL WHERE item IN(SELECT value FROM json_each(?1))",
    ] {
        sqlx::query(statement)
            .bind(&items)
            .execute(&mut *db)
            .await?;
    }
    Ok(())
}

/// What `invalidated_sources` triggers clear for an erased event, for a message that itself stays.
async fn scrub_copies(db: &mut SqliteConnection, shown: &str, events: &str) -> Result<()> {
    for statement in [
        "UPDATE exec_public_tails SET message=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE compact_jobs SET state='invalid',summary=NULL,focus=NULL,diagnostic='source_erased'
          WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE compact_fragments SET message=NULL WHERE job IN(
          SELECT id FROM compact_jobs WHERE execution IN(SELECT value FROM json_each(?1)))",
        "UPDATE history_anchors SET query='{}' WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE history_anchor_rows SET projection=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE history_public_anchors SET args='{}',blueprint='{}' WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE history_public_rows SET body=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE tool_artifacts SET body=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE short_state SET text='' WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE host_calls SET args='{}',result=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE host_late_receipts SET body=NULL WHERE handle IN(
          SELECT handle FROM host_calls WHERE execution IN(SELECT value FROM json_each(?1)))",
        "UPDATE social_parts SET params='{}' WHERE namespace IN(SELECT value FROM json_each(?1))
          AND NOT EXISTS(SELECT 1 FROM social_outbound o WHERE o.namespace=social_parts.namespace AND o.child=social_parts.child)",
        "UPDATE work_proposals SET summary=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE work_progress SET latest=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
        "UPDATE work_nodes SET goal=NULL,note=NULL,summary=NULL WHERE owner_execution IN(SELECT value FROM json_each(?1))
          OR id IN(SELECT work FROM work_sources WHERE event IN(SELECT value FROM json_each(?2)))",
        "UPDATE work_mail SET body=NULL WHERE origin_execution IN(SELECT value FROM json_each(?1))
          OR id IN(SELECT mail FROM work_wait_mail WHERE source_event IN(SELECT value FROM json_each(?2)))",
        "UPDATE exec_compacts SET base=NULL,selected=NULL,retained=NULL,summary=NULL,state='invalid',diagnostic='source_erased'
          WHERE execution IN(SELECT value FROM json_each(?1))
          OR work IN(SELECT work FROM work_sources WHERE event IN(SELECT value FROM json_each(?2)))",
        "UPDATE extraction_batches SET state=CASE WHEN state='committed' THEN state ELSE 'invalid' END,task='{}',
          diagnostic='selected_source_erased' WHERE execution IN(SELECT value FROM json_each(?1))
          OR id IN(SELECT batch FROM extraction_sources WHERE event IN(SELECT value FROM json_each(?2)))",
        "UPDATE extraction_events SET state='erased' WHERE state='reserved'
          AND batch IN(SELECT id FROM extraction_batches WHERE state='invalid')",
        "UPDATE compact_manual SET focus=NULL WHERE event IN(SELECT value FROM json_each(?2))",
        "UPDATE work_native_controls SET body='{}' WHERE event IN(SELECT value FROM json_each(?2))",
        "UPDATE maintenance_previews SET actions=NULL,state='erased' WHERE id IN(
          SELECT preview FROM maintenance_sources WHERE event IN(SELECT value FROM json_each(?2)))",
        "UPDATE maintenance_evidence SET source=NULL WHERE preview IN(
          SELECT preview FROM maintenance_sources WHERE event IN(SELECT value FROM json_each(?2)))",
        "UPDATE maintenance_extraction_details SET body=NULL WHERE preview IN(
          SELECT preview FROM maintenance_sources WHERE event IN(SELECT value FROM json_each(?2)))",
    ] {
        let mut query = sqlx::query(statement).bind(shown);
        if statement.contains("?2") {
            query = query.bind(events);
        }
        query.execute(&mut *db).await?;
    }
    Ok(())
}

/// Control receipts of other operators. They carry no message time, so only a number nobody else ever
/// held is certainly this person's.
async fn scrub_receipts(db: &mut SqliteConnection, held: &[Held]) -> Result<()> {
    let names: BTreeSet<String> = held
        .iter()
        .filter(|h| h.only)
        .map(|h| h.native.clone())
        .collect();
    let rows: Vec<(String, String)> = sqlx::query_as(
        "SELECT r.key,r.value FROM core_meta r WHERE r.key LIKE 'control-receipt:%'
         AND EXISTS(SELECT 1 FROM json_each(?) n WHERE instr(r.value,n.value)>0) ORDER BY r.key",
    )
    .bind(serde_json::to_string(&names)?)
    .fetch_all(&mut *db)
    .await?;
    for (key, raw) in rows {
        let mut receipt: Value = serde_json::from_str(&raw)?;
        let before = receipt["result"].clone();
        redact_json(&mut receipt["result"], &names);
        if receipt["result"] != before {
            sqlx::query("UPDATE core_meta SET value=? WHERE key=?")
                .bind(receipt.to_string())
                .bind(key)
                .execute(&mut *db)
                .await?;
        }
    }
    Ok(())
}

/// The platform can deliver the same message again after the forget. Take the same person out of the
/// arriving copy, so that it still compares equal to the stored one.
pub(crate) async fn replay(
    db: &mut SqliteConnection,
    event: i64,
    frame: &mut Frame,
) -> Result<bool> {
    let people: Vec<String> = sqlx::query_scalar(
        "SELECT person FROM forgotten_people WHERE watermark IN(
           SELECT f.watermark FROM event_person_mentions m JOIN forgotten_people f USING(person) WHERE m.event=?)
         ORDER BY person",
    )
    .bind(event)
    .fetch_all(&mut *db)
    .await?;
    let old = stored(db, event).await?;
    let mut hits = old.hits(&people, &[]);
    hits.extend(
        old.rows
            .iter()
            .enumerate()
            .filter(|(_, row)| row["native"] == MARKER)
            .map(|(n, _)| n),
    );
    if hits.is_empty() {
        return Ok(false);
    }
    let held = held(db, &serde_json::to_string(&people)?).await?;
    redact(frame, &hits, &mut old.names(&people, &held));
    Ok(true)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn names(items: &[&str]) -> BTreeSet<String> {
        items.iter().map(|s| (*s).to_owned()).collect()
    }

    fn frame(text: Option<&str>, segments: Value) -> Frame {
        serde_json::from_value(json!({
            "source":"s","native_id":null,"account":"a","bot_stage":"b","space":null,"topic":null,
            "occurred":1,"observed":1,"kind":"message","segments":segments,"text":text,
        }))
        .unwrap()
    }

    #[test]
    fn only_a_whole_number_is_the_person() {
        let n = names(&["1001", "10015"]);
        assert_eq!(
            clean("1001 问 10012、21001、1001-2、a1001，(1001)：10015", &n),
            "[已删除用户] 问 10012、21001、1001-2、a1001，([已删除用户])：[已删除用户]"
        );
        assert_eq!(clean("", &n), "");
        assert_eq!(clean("1001", &names(&[""])), "1001");
    }

    #[test]
    fn spans_follow_the_text_they_name() {
        let text = "😸1001 [提及1001] 和 [提及Agent] 1001";
        let span = |part: &str| {
            let start = text[..text.find(part).unwrap()].chars().count();
            (start, start + part.chars().count())
        };
        let (person, agent) = (span("[提及1001]"), span("[提及Agent]"));
        let mut f = frame(
            Some(text),
            json!([
                {"type":"mention","account":"x","native":"1001","label":"Bob","span":{"segment":0,"start":person.0,"end":person.1}},
                {"type":"mention","account":"y","native":"9","label":"9","span":{"segment":1,"start":agent.0,"end":agent.1}},
                {"type":"reply","native_id":"1001","snapshot":{"text":"1001 说","segments":["1001"],"attachments":[]}},
            ]),
        );
        let mut rows = vec![
            json!({"position":0,"native":"1001","label":"Bob","account":"x","assignment":"s","original":"p","text_start":0,"text_end":0}),
            json!({"position":1,"native":"9","label":"9","account":"y","assignment":"t","original":null,"text_start":0,"text_end":0}),
        ];
        let hits = BTreeSet::from([0]);
        let mut known = BTreeSet::new();
        redact(&mut f, &hits, &mut known);
        annotate(&mut rows, &f, &hits);
        let output: Vec<char> = f.text.as_ref().unwrap().chars().collect();
        let part = |row: &Value| {
            let at = |key: &str| usize::try_from(row[key].as_u64().unwrap()).unwrap();
            output[at("text_start")..at("text_end")]
                .iter()
                .collect::<String>()
        };
        assert_eq!(part(&rows[0]), "[提及[已删除用户]]");
        assert_eq!(part(&rows[1]), "[提及Agent]");
        assert_eq!(rows[0]["original"], "p");
        assert_eq!(rows[0]["account"], Value::Null);
        assert_eq!(rows[1]["account"], "y");
        let saved = serde_json::to_value(&f).unwrap();
        assert_eq!(saved["segments"][0]["native"], MARKER);
        assert_eq!(saved["segments"][0]["label"], MARKER);
        assert_eq!(saved["segments"][2]["native_id"], "1001");
        assert_eq!(
            saved["segments"][2]["snapshot"]["text"],
            format!("{MARKER} 说")
        );
        // A second pass over what is stored changes nothing.
        let mut again = f.clone();
        redact(&mut again, &hits, &mut known);
        assert!(again == f);
    }

    #[test]
    fn spans_without_a_text_field_count_joined_segments() {
        let mut f = frame(
            None,
            json!([
                {"type":"text","text":"1001 "},
                {"type":"mention","native":"1001","label":"","span":{"segment":1,"start":7,"end":9}},
                {"type":"text","text":"去1001吧"},
            ]),
        );
        redact(&mut f, &BTreeSet::from([0]), &mut BTreeSet::new());
        let saved = serde_json::to_value(&f).unwrap();
        // "1001 去1001吧": 7..9 lies inside the second number, which became the marker at 9..16.
        assert_eq!(
            saved["segments"][1]["span"],
            json!({"segment":1,"start":9,"end":16})
        );
        assert_eq!(moved(usize::MAX, &[(0, 1)], true), usize::MAX);
    }

    #[test]
    fn json_numbers_and_escaped_text_stay_valid() {
        let mut value =
            json!({"owner":1001,"keep":true,"near":10012,"note":"escaped \"1001\"","1001":[1001]});
        redact_json(&mut value, &names(&["1001"]));
        assert_eq!(
            value,
            json!({"owner":MARKER,"keep":true,"near":10012,"note":format!("escaped \"{MARKER}\""),MARKER:[MARKER]})
        );
    }

    #[test]
    fn a_sent_message_changes_only_when_it_mentions_the_person() {
        let n = names(&["1001"]);
        let mut plain = json!({"group_id":1001,"message":[{"type":"text","data":{"text":"1001"}}]});
        let before = plain.clone();
        assert!(!redact_sent(&mut plain, &n));
        assert_eq!(plain, before);
        let mut named = json!({"group_id":1001,"message":[{"type":"at","data":{"qq":"1001"}},
            {"type":"at","data":{"qq":"10012"}},{"type":"text","data":{"text":" 1001 好"}}]});
        assert!(redact_sent(&mut named, &n));
        assert_eq!(
            named,
            json!({"group_id":1001,"message":[{"type":"at","data":{"qq":MARKER}},
                {"type":"at","data":{"qq":"10012"}},{"type":"text","data":{"text":format!(" {MARKER} 好")}}]})
        );
    }

    #[test]
    fn a_number_belongs_to_whoever_held_it_then() {
        let stage = |from, until, only| Held {
            platform: "qq".into(),
            namespace: "n".into(),
            native: "1001".into(),
            account: "x".into(),
            from,
            until,
            only,
        };
        let first = stage(None, Some(200), false);
        assert!(first.at("qq", "n", Some(199)));
        assert!(!first.at("qq", "n", Some(200)));
        assert!(!first.at("qq", "other", Some(1)));
        assert!(!first.at("qq", "n", None));
        assert!(stage(Some(5), None, true).at("qq", "n", None));
    }
}
