//! Another person's message stays when somebody it mentions is forgotten; the number it held does not.
//! A message is touched only when one of its mentions belongs to the forgotten person at the time it
//! was sent, so a number later given to somebody else keeps that person's mentions.
//!
//! Each cleaned message keeps one `mention_cleanups` row per forget: which of its mentions were the
//! person's and which of their accounts' numbers left the text. A redelivery is compared by that row, never
//! by who holds the number by then, and what was made from the message is cleaned by the same numbers.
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
type Names = BTreeSet<String>;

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

/// One change to a text. A number split over several segments leaves its marker in the first of them.
#[derive(Clone, Copy)]
struct Edit {
    start: usize,
    end: usize,
    mark: bool,
}
impl Edit {
    fn whole(&(start, end): &(usize, usize)) -> Self {
        Self {
            start,
            end,
            mark: true,
        }
    }
}

fn replaced(text: &str, edits: &[Edit]) -> String {
    let mut output = String::with_capacity(text.len());
    let mut last = 0;
    for edit in edits {
        output.push_str(&text[last..edit.start]);
        if edit.mark {
            output.push_str(MARKER);
        }
        last = edit.end;
    }
    output.push_str(&text[last..]);
    output
}

fn clean(text: &str, names: &BTreeSet<String>) -> String {
    let edits: Vec<_> = find(text, names).iter().map(Edit::whole).collect();
    replaced(text, &edits)
}

/// The parts of joined ranges that fall in each part of the joined text.
fn split(parts: &[usize], ranges: &[(usize, usize)]) -> Vec<Vec<Edit>> {
    let mut base = 0;
    parts
        .iter()
        .map(|&length| {
            let from = base;
            base += length;
            ranges
                .iter()
                .filter_map(|&(start, end)| {
                    let (low, high) = (start.max(from), end.min(from + length));
                    (low < high).then(|| Edit {
                        start: low - from,
                        end: high - from,
                        mark: start >= from,
                    })
                })
                .collect()
        })
        .collect()
}

/// Clean adjoining texts as the one text a reader sees.
fn clean_run(texts: &mut [&mut String], names: &BTreeSet<String>) {
    let joined: String = texts.iter().map(|text| text.as_str()).collect();
    let lengths: Vec<_> = texts.iter().map(|text| text.len()).collect();
    for (text, edits) in texts.iter_mut().zip(split(&lengths, &find(&joined, names))) {
        **text = replaced(text, &edits);
    }
}

/// Where each text segment stands in the message's own text, or nothing when the two do not agree.
fn placed(text: &str, segments: &[Segment]) -> Option<Vec<usize>> {
    let mut at = 0;
    let mut starts = Vec::new();
    for segment in segments {
        match segment {
            Segment::Text { text: part } => {
                let start = if text[at..].starts_with(part.as_str()) {
                    at
                } else {
                    at + text[at..].find(part.as_str())?
                };
                starts.push(start);
                at = start + part.len();
            }
            Segment::Mention {
                span: Some(span), ..
            } => {
                let end = text
                    .char_indices()
                    .nth(span.end)
                    .map_or(text.len(), |(byte, _)| byte);
                at = at.max(end);
            }
            _ => {}
        }
    }
    Some(starts)
}

/// The names in a message as its readers see it: in its own text, and in its text segments joined, which is
/// what memory reads. Returns the edits of the own text and the ranges of the joined segments.
fn locate(frame: &Frame, names: &BTreeSet<String>) -> (Vec<Edit>, Vec<(usize, usize)>) {
    let parts: Vec<&str> = frame
        .segments
        .iter()
        .filter_map(|segment| match segment {
            Segment::Text { text } => Some(text.as_str()),
            _ => None,
        })
        .collect();
    let joined = find(&parts.concat(), names);
    let Some(text) = &frame.text else {
        return (Vec::new(), joined);
    };
    let mut own: Vec<Edit> = find(text, names).iter().map(Edit::whole).collect();
    let Some(starts) = placed(text, &frame.segments) else {
        return (own, joined);
    };
    let mut from = 0;
    let slots: Vec<(usize, usize, usize)> = parts
        .iter()
        .zip(starts)
        .map(|(part, start)| {
            let slot = (from, start, part.len());
            from += part.len();
            slot
        })
        .collect();
    let mut ranges = Vec::new();
    for edit in &own {
        let mut covered: Option<(usize, usize)> = None;
        for &(base, start, length) in &slots {
            let (low, high) = (edit.start.max(start), edit.end.min(start + length));
            if low < high {
                let (low, high) = (base + low - start, base + high - start);
                covered = Some((covered.map_or(low, |(first, _)| first), high));
            }
        }
        ranges.extend(covered);
    }
    for (first, last) in joined {
        if ranges.iter().any(|&(a, b)| a < last && first < b) {
            continue;
        }
        ranges.push((first, last));
        for &(base, start, length) in &slots {
            let (low, high) = (first.max(base), last.min(base + length));
            if low < high {
                own.push(Edit {
                    start: start + low - base,
                    end: start + high - base,
                    mark: first >= base,
                });
            }
        }
    }
    own.sort_by_key(|edit| edit.start);
    ranges.sort_unstable();
    (own, ranges)
}

/// Mention spans count Unicode scalars, not bytes: where each edit is, and how long what replaces it is.
fn scalars(text: &str, edits: &[Edit]) -> Vec<(usize, usize, usize)> {
    let width = MARKER.chars().count();
    edits
        .iter()
        .map(|edit| {
            let first = text[..edit.start].chars().count();
            (
                first,
                first + text[edit.start..edit.end].chars().count(),
                if edit.mark { width } else { 0 },
            )
        })
        .collect()
}

/// Where a scalar offset lands after the edits. An offset inside a replaced name moves to the
/// marker's near edge.
fn moved(at: usize, edits: &[(usize, usize, usize)], end: bool) -> usize {
    let mut output = 0_usize;
    let mut last = 0;
    for &(start, stop, width) in edits {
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
    let (own, ranges) = locate(frame, names);
    let edits = if let Some(text) = &mut frame.text {
        let edits = scalars(text, &own);
        *text = replaced(text, &own);
        edits
    } else {
        // Without its own text the message reads as its text segments joined, and spans count in that.
        let joined: String = frame
            .segments
            .iter()
            .filter_map(|segment| match segment {
                Segment::Text { text } => Some(text.as_str()),
                _ => None,
            })
            .collect();
        let whole: Vec<_> = ranges.iter().map(Edit::whole).collect();
        scalars(&joined, &whole)
    };
    let mut texts: Vec<&mut String> = frame
        .segments
        .iter_mut()
        .filter_map(|segment| match segment {
            Segment::Text { text } => Some(text),
            _ => None,
        })
        .collect();
    let lengths: Vec<_> = texts.iter().map(|text| text.len()).collect();
    for (text, edits) in texts.iter_mut().zip(split(&lengths, &ranges)) {
        **text = replaced(text, &edits);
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
                clean_run(&mut snapshot.segments.iter_mut().collect::<Vec<_>>(), names);
                for item in &mut snapshot.attachments {
                    *item = clean(item, names);
                }
            }
            _ => {}
        }
    }
}

/// The mentions column repeats each mention segment in order. The forgotten Person ID goes too: every reader
/// of the column may show it to a model. The `mention_cleanups` row is what keeps plugins from reading this
/// event again (`participation_erased_mentions`).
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
            row["original"] = Value::Null;
        }
        row["label"] = json!(label);
        if let Some(span) = span {
            row["text_start"] = json!(span.start);
            row["text_end"] = json!(span.end);
        }
    }
}

/// A field that says whose or which account something is. Only there is a JSON number a person's.
fn identity(key: &str) -> bool {
    matches!(
        key,
        "qq" | "uin"
            | "native"
            | "account"
            | "user"
            | "owner"
            | "sender"
            | "target"
            | "actor"
            | "operator"
            | "peer"
            | "member"
            | "contact"
    ) || [
        "native_id",
        "account_id",
        "user_id",
        "owner_id",
        "sender_id",
        "target_id",
        "actor_id",
        "operator_id",
        "peer_id",
        "member_id",
        "contact_id",
    ]
    .iter()
    .any(|name| key.ends_with(name))
}

/// A field that counts or versions something, whatever type it is written in.
fn counter(key: &str) -> bool {
    [
        "revision",
        "version",
        "generation",
        "epoch",
        "sequence",
        "watermark",
        "count",
        "size",
    ]
    .iter()
    .any(|name| key.ends_with(name))
}

/// Parsed JSON, so that a number written as a number goes too and the rest stays valid. An object that names
/// its platform is cleaned by the numbers held there.
fn redact_field(
    key: &str,
    value: &mut Value,
    platform: Option<&str>,
    held: &dyn Fn(Option<&str>) -> Names,
) {
    let person = |text: &str| held(platform).contains(text);
    match value {
        Value::String(text) if !counter(key) => *text = clean(text, &held(platform)),
        Value::Number(number) if (identity(key) || person(key)) && person(&number.to_string()) => {
            *value = json!(MARKER);
        }
        Value::Array(items) => {
            for item in items {
                redact_field(key, item, platform, held);
            }
        }
        Value::Object(fields) => {
            let own = fields
                .get("platform")
                .and_then(Value::as_str)
                .map(str::to_owned);
            let platform = own.as_deref().or(platform);
            let names = held(platform);
            *fields = std::mem::take(fields)
                .into_iter()
                .map(|(key, mut item)| {
                    redact_field(&key, &mut item, platform, held);
                    (clean(&key, &names), item)
                })
                .collect();
        }
        _ => {}
    }
}

fn redact_json(value: &mut Value, names: &Names) {
    redact_field("", value, None, &|_| names.clone());
}

/// One stage in which a forgotten person held an account.
struct Held {
    stage: String,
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
    String,
    Option<i64>,
    Option<i64>,
    bool,
);
type Sent = (i64, String, String, String, Option<i64>, String, String);

/// The stages a condition over one JSON list selects.
async fn stages(db: &mut SqliteConnection, which: &str, list: &str) -> Result<Vec<Held>> {
    // The first holder's unknown start is unbounded; a later holder's is when it was first seen.
    let rows: Vec<Stage> = sqlx::query_as(&format!(
        "SELECT s.id,a.platform,a.namespace,a.native,a.id,
           CASE WHEN s.previous IS NULL THEN s.started_at ELSE coalesce(s.started_at,s.first_observed) END,
           s.ended_at,(SELECT count(*) FROM assignments every WHERE every.account_id=a.id)=1
         FROM assignments s JOIN accounts a ON a.id=s.account_id
         WHERE {which} IN(SELECT value FROM json_each(?)) ORDER BY s.id",
    ))
    .bind(list)
    .fetch_all(db)
    .await?;
    Ok(rows
        .into_iter()
        .map(
            |(stage, platform, namespace, native, account, from, until, only)| Held {
                stage,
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

async fn held(db: &mut SqliteConnection, people: &str) -> Result<Vec<Held>> {
    stages(db, "s.original_person", people).await
}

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

/// Yuki's own sent messages that mention the person: the retained delivery and its planned part.
async fn rewrite_sent(
    db: &mut SqliteConnection,
    people: &[String],
    held: &[Held],
) -> Result<BTreeMap<i64, Names>> {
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
        let mut names: Names = held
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
    let mut run: Vec<&mut String> = Vec::new();
    for part in parts {
        if named(part) {
            clean_run(&mut run, names);
            run.clear();
            part["data"] = json!({"qq":MARKER});
            continue;
        }
        let kind = part["type"].as_str().unwrap_or_default().to_owned();
        let Some(data) = part.get_mut("data") else {
            continue;
        };
        // Texts next to each other read as one, so a number may stand across two of them.
        if kind == "text" && data["text"].is_string() {
            if let Some(Value::String(text)) = data.get_mut("text") {
                run.push(text);
            }
            continue;
        }
        clean_run(&mut run, names);
        run.clear();
        if !matches!(kind.as_str(), "at" | "reply" | "face") {
            redact_json(data, names);
        }
    }
    clean_run(&mut run, names);
    true
}

fn json_keys<K: serde::Serialize, V>(map: &BTreeMap<K, V>) -> Result<String> {
    Ok(serde_json::to_string(&map.keys().collect::<Vec<_>>())?)
}

/// Every execution that read one of these messages, each with the names that left what it read. Yuki's own
/// messages are read without an event of their own: through an extraction, a history page, a Compact or a
/// delivery. An execution started from a reader read what its parent did.
async fn readers(
    db: &mut SqliteConnection,
    events: &BTreeMap<i64, Names>,
    sent: &BTreeMap<i64, Names>,
) -> Result<BTreeMap<String, Names>> {
    let rows: Vec<(String, Option<i64>, Option<i64>)> = sqlx::query_as(
        "WITH RECURSIVE item(id,event,outbound) AS (
           SELECT id,source_event,outbound FROM history_items WHERE source_event IN(SELECT value FROM json_each(?1))
             OR outbound IN(SELECT value FROM json_each(?2))
         ), folded(job,event,outbound) AS (
           SELECT f.job,i.event,i.outbound FROM item i JOIN compact_fragments f ON f.item=i.id
           UNION SELECT j.id,p.event,p.outbound FROM folded p JOIN compact_jobs j ON j.prior_checkpoint=p.job
         ), reader(execution,event,outbound) AS (
           SELECT id,source,NULL FROM executions WHERE source IN(SELECT value FROM json_each(?1))
           UNION SELECT execution,event,NULL FROM main_dependencies WHERE event IN(SELECT value FROM json_each(?1))
           UNION SELECT execution,event,NULL FROM main_inputs WHERE event IN(SELECT value FROM json_each(?1))
           UNION SELECT namespace,NULL,id FROM social_outbound WHERE id IN(SELECT value FROM json_each(?2))
           UNION SELECT b.execution,NULL,o.outbound FROM extraction_outbound o JOIN extraction_batches b ON b.id=o.batch
             WHERE o.outbound IN(SELECT value FROM json_each(?2))
           UNION SELECT d.execution,NULL,p.outbound FROM personal_deliveries p JOIN main_dependencies d ON d.event=p.event
             WHERE p.outbound IN(SELECT value FROM json_each(?2))
           UNION SELECT d.execution,NULL,o.id FROM social_outbound o JOIN main_dependencies d ON d.event=o.echo_event
             WHERE o.id IN(SELECT value FROM json_each(?2))
           UNION SELECT r.execution,i.event,i.outbound FROM item i JOIN history_anchor_rows r ON r.item=i.id
           UNION SELECT r.execution,i.event,i.outbound FROM item i JOIN history_public_rows r ON r.item=i.id
           UNION SELECT v.execution,i.event,i.outbound FROM item i JOIN compact_view_items v ON v.item=i.id
           UNION SELECT j.execution,p.event,p.outbound FROM folded p JOIN compact_jobs j ON j.id=p.job
           UNION SELECT v.execution,p.event,p.outbound FROM folded p JOIN compact_views v ON v.checkpoint=p.job
           UNION SELECT child.id,r.event,r.outbound FROM reader r JOIN main_origins o ON o.parent=r.execution
             JOIN executions child ON child.origin=o.ref
         ) SELECT execution,event,outbound FROM reader",
    )
    .bind(json_keys(events)?)
    .bind(json_keys(sent)?)
    .fetch_all(db)
    .await?;
    let mut found: BTreeMap<String, Names> = BTreeMap::new();
    for (execution, event, outbound) in rows {
        let names = event
            .and_then(|id| events.get(&id))
            .or_else(|| outbound.and_then(|id| sent.get(&id)));
        found
            .entry(execution)
            .or_default()
            .extend(names.into_iter().flatten().cloned());
    }
    Ok(found)
}

/// The facts that rest on these messages or on what their readers were told, with the names each could have
/// taken from its own evidence.
async fn supported(
    db: &mut SqliteConnection,
    events: &BTreeMap<i64, Names>,
    shown: &BTreeMap<String, Names>,
) -> Result<BTreeMap<String, Names>> {
    let rows: Vec<(String, Option<i64>, Option<String>)> = sqlx::query_as(
        "SELECT fact,event,origin_execution FROM memory_evidence WHERE event IN(SELECT value FROM json_each(?1))
         OR origin_execution IN(SELECT value FROM json_each(?2))",
    )
    .bind(json_keys(events)?)
    .bind(json_keys(shown)?)
    .fetch_all(db)
    .await?;
    let mut found: BTreeMap<String, Names> = BTreeMap::new();
    for (fact, event, execution) in rows {
        let names = event
            .and_then(|id| events.get(&id))
            .or_else(|| execution.and_then(|id| shown.get(&id)));
        found
            .entry(fact)
            .or_default()
            .extend(names.into_iter().flatten().cloned());
    }
    Ok(found)
}

/// Take the names out of a fact's own words. What was computed from the old words is dropped and made again.
async fn clean_fact(db: &mut SqliteConnection, fact: &str, names: &Names) -> Result<bool> {
    let (title, published): (Option<String>, Option<String>) =
        sqlx::query_as("SELECT title,prompt_before_title FROM memory_facts WHERE id=?")
            .bind(fact)
            .fetch_one(&mut *db)
            .await?;
    let kept = (
        title.as_ref().map(|text| clean(text, names)),
        published.as_ref().map(|text| clean(text, names)),
    );
    let mut changed = kept != (title, published);
    if changed {
        sqlx::query("UPDATE memory_facts SET title=?,prompt_before_title=? WHERE id=?")
            .bind(kept.0)
            .bind(kept.1)
            .bind(fact)
            .execute(&mut *db)
            .await?;
    }
    let bodies: Vec<(i64, String)> = sqlx::query_as(
        "SELECT revision,body FROM memory_versions WHERE fact=? AND body IS NOT NULL",
    )
    .bind(fact)
    .fetch_all(&mut *db)
    .await?;
    let mut rewritten = false;
    for (revision, body) in bodies {
        let kept = clean(&body, names);
        if kept != body {
            rewritten = true;
            sqlx::query("UPDATE memory_versions SET body=? WHERE fact=? AND revision=?")
                .bind(kept)
                .bind(fact)
                .bind(revision)
                .execute(&mut *db)
                .await?;
        }
    }
    if rewritten {
        changed = true;
        for statement in [
            "DELETE FROM fact_vectors WHERE fact=?",
            "UPDATE embedding_items SET state='stale' WHERE fact=? AND state!='released'",
            "DELETE FROM memory_retrieval_fts WHERE rowid=(SELECT number FROM memory_facts WHERE id=?)",
            "INSERT INTO memory_retrieval_fts(rowid,content,memory_key,category)
              SELECT number,content,fact_key,category FROM retrieval_documents WHERE id=?",
        ] {
            sqlx::query(statement).bind(fact).execute(&mut *db).await?;
        }
    }
    Ok(changed)
}

/// Other people's memories of these messages: a profile written from an affected fact goes whole, with its
/// versions, as upstream deletes it, and the facts lose the names. `shown` gains whoever read those facts, a
/// vector request included.
async fn scrub_memories(
    db: &mut SqliteConnection,
    events: &BTreeMap<i64, Names>,
    shown: &mut BTreeMap<String, Names>,
) -> Result<()> {
    loop {
        let facts = supported(db, events, shown).await?;
        for table in ["memory_profile_versions", "memory_profiles"] {
            sqlx::query(&format!(
                "DELETE FROM {table} WHERE person IN(
                  SELECT p.id FROM memory_facts f JOIN persons p ON p.id=f.person WHERE f.id IN(SELECT value FROM json_each(?1))
                  UNION SELECT p.current_root FROM memory_facts f JOIN persons p ON p.id=f.person
                   WHERE f.id IN(SELECT value FROM json_each(?1)))"
            ))
            .bind(json_keys(&facts)?)
            .execute(&mut *db)
            .await?;
        }
        let mut changed = BTreeMap::new();
        for (fact, names) in facts {
            if clean_fact(db, &fact, &names).await? {
                changed.insert(fact, names);
            }
        }
        if changed.is_empty() {
            return Ok(());
        }
        let rows: Vec<(String, String)> = sqlx::query_as(
            "WITH RECURSIVE reader(execution,fact) AS (
               SELECT execution,fact FROM memory_reads WHERE fact IN(SELECT value FROM json_each(?1))
               UNION SELECT r.execution,i.fact FROM embedding_items i JOIN embedding_requests r ON r.logical=i.logical
                 WHERE i.fact IN(SELECT value FROM json_each(?1))
               UNION SELECT child.id,r.fact FROM reader r JOIN main_origins o ON o.parent=r.execution
                 JOIN executions child ON child.origin=o.ref
             ) SELECT execution,fact FROM reader",
        )
        .bind(json_keys(&changed)?)
        .fetch_all(&mut *db)
        .await?;
        for (execution, fact) in rows {
            shown
                .entry(execution)
                .or_default()
                .extend(changed[&fact].iter().cloned());
        }
    }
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
    let mut events = BTreeMap::new();
    for event in candidates {
        if let Some(names) = rewrite(db, event, &people, &held, watermark).await? {
            events.insert(event, names);
        }
    }
    let sent = rewrite_sent(db, &people, &held).await?;
    scrub_receipts(db, &held).await?;
    // The aliases an extraction offered: a mentioned member by Person ID, or a member's display name.
    sqlx::query(
        "UPDATE extraction_sources SET subjects=NULL WHERE EXISTS(SELECT 1 FROM json_each(extraction_sources.subjects) s
          JOIN json_each(?) p ON p.value=s.value)",
    )
    .bind(family)
    .execute(&mut *db)
    .await?;
    if events.is_empty() && sent.is_empty() {
        return Ok(());
    }
    let messages = json_keys(&events)?;
    reindex(db, &messages, &json_keys(&sent)?).await?;
    let mut shown = readers(db, &events, &sent).await?;
    scrub_memories(db, &events, &mut shown).await?;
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
    scrub_copies(db, &list, &messages).await?;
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
        "UPDATE extraction_sources SET subjects=NULL WHERE batch IN(
          SELECT id FROM extraction_batches WHERE execution IN(SELECT value FROM json_each(?1)))
          OR event IN(SELECT value FROM json_each(?2))",
        // The messages stay, so a batch that was never sent gives them back to the queue.
        "UPDATE extraction_events SET state='queued',batch=NULL WHERE state='reserved' AND batch IN(
          SELECT b.id FROM extraction_batches b WHERE b.state='invalid' AND b.execution IN(SELECT value FROM json_each(?1))
          AND NOT EXISTS(SELECT 1 FROM model_attempts a WHERE a.logical=b.logical))
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=extraction_events.event)",
        "UPDATE embedding_query_hits SET cache_key=NULL WHERE execution IN(SELECT value FROM json_each(?1))",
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

/// Control receipts of other operators, each by the numbers the person held when it was written. A receipt
/// that names no platform keeps a number somebody else also held then.
async fn scrub_receipts(db: &mut SqliteConnection, held: &[Held]) -> Result<()> {
    let numbers = serde_json::to_string(&held.iter().map(|h| &h.native).collect::<BTreeSet<_>>())?;
    let mut others = stages(db, "a.native", &numbers).await?;
    others.retain(|other| held.iter().all(|h| h.stage != other.stage));
    let rows: Vec<(String, String)> = sqlx::query_as(
        "SELECT r.key,r.value FROM core_meta r WHERE r.key LIKE 'control-receipt:%'
         AND EXISTS(SELECT 1 FROM json_each(?) n WHERE instr(r.value,n.value)>0) ORDER BY r.key",
    )
    .bind(&numbers)
    .fetch_all(&mut *db)
    .await?;
    for (key, raw) in rows {
        let mut receipt: Value = serde_json::from_str(&raw)?;
        let at = receipt["updated_at"]
            .as_str()
            .and_then(|at| chrono::DateTime::parse_from_rfc3339(at).ok())
            .map(|at| at.timestamp_millis());
        let before = receipt["result"].clone();
        redact_field("result", &mut receipt["result"], None, &|platform| {
            numbers_at(held, &others, platform, at)
        });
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

/// The numbers that were the person's and nobody else's at one time, on one platform or on any.
fn numbers_at(held: &[Held], others: &[Held], platform: Option<&str>, at: Option<i64>) -> Names {
    let rivals = |h: &Held, at: Option<i64>| {
        others.iter().any(|other| {
            other.native == h.native
                && platform.is_none_or(|platform| platform == other.platform)
                && at.is_none_or(|at| other.at(&other.platform, &other.namespace, Some(at)))
        })
    };
    held.iter()
        .filter(|h| platform.is_none_or(|platform| platform == h.platform))
        .filter(|h| {
            !rivals(h, None)
                || at.is_some_and(|at| {
                    h.at(&h.platform, &h.namespace, Some(at)) && !rivals(h, Some(at))
                })
        })
        .map(|h| h.native.clone())
        .collect()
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

/// The platform can deliver the same message again after the forget. Repeat on the arriving copy what was
/// done to the stored one, so that it still compares equal.
pub(crate) async fn replay(
    db: &mut SqliteConnection,
    event: i64,
    frame: &mut Frame,
) -> Result<bool> {
    let cleanups: Vec<(String, String, String)> = sqlx::query_as(
        "SELECT c.mentions,c.stages,p.members FROM mention_cleanups c JOIN person_forgets p USING(watermark)
         WHERE c.event=? ORDER BY c.watermark",
    )
    .bind(event)
    .fetch_all(&mut *db)
    .await?;
    for (hits, stage, members) in &cleanups {
        let mut names: Names = serde_json::from_str(members)?;
        names.extend(
            stages(db, "s.id", stage)
                .await?
                .into_iter()
                .map(|h| h.native),
        );
        redact(frame, &serde_json::from_str(hits)?, &mut names);
    }
    Ok(!cleanups.is_empty())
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
        assert_eq!(rows[0]["original"], Value::Null);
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
        assert_eq!(moved(usize::MAX, &[(0, 1, 7)], true), usize::MAX);
    }

    fn texts(frame: &Frame) -> Vec<&str> {
        frame
            .segments
            .iter()
            .filter_map(|segment| match segment {
                Segment::Text { text } => Some(text.as_str()),
                _ => None,
            })
            .collect()
    }

    #[test]
    fn a_number_is_matched_in_the_joined_text() {
        let mention = json!({"type":"mention","native":"1001","label":""});
        // Split over two segments it is still the number; run into the next one it is another.
        let mut f = frame(
            None,
            json!([mention, {"type":"text","text":"问10"}, {"type":"text","text":"01，"},
                {"type":"text","text":"1001"}, {"type":"text","text":"2 和"}]),
        );
        redact(&mut f, &BTreeSet::from([0]), &mut BTreeSet::new());
        assert_eq!(
            texts(&f),
            [format!("问{MARKER}").as_str(), "，", "1001", "2 和"]
        );
        // With its own text, a mention between two segments keeps them apart in that text.
        let own = "😸1001[提及1001]2，10[提及Agent]01";
        let span = |start: usize, part: &str| json!({"segment":0,"start":start,"end":start+part.chars().count()});
        let mut f = frame(
            Some(own),
            json!([{"type":"text","text":"😸10"}, {"type":"text","text":"01"},
                {"type":"mention","native":"1001","label":"","span":span(5, "[提及1001]")},
                {"type":"text","text":"2，10"},
                {"type":"mention","native":"9","label":"","span":span(17, "[提及Agent]")},
                {"type":"text","text":"01"}]),
        );
        redact(&mut f, &BTreeSet::from([0]), &mut BTreeSet::new());
        let text = f.text.clone().unwrap();
        assert_eq!(
            text,
            format!("😸{MARKER}[提及{MARKER}]2，{MARKER}[提及Agent]")
        );
        assert_eq!(
            texts(&f),
            [
                format!("😸{MARKER}").as_str(),
                "",
                format!("2，{MARKER}").as_str(),
                ""
            ]
        );
        let shown: Vec<char> = text.chars().collect();
        let spans: Vec<String> = f
            .segments
            .iter()
            .filter_map(|segment| match segment {
                Segment::Mention {
                    span: Some(span), ..
                } => Some(shown[span.start..span.end].iter().collect()),
                _ => None,
            })
            .collect();
        assert_eq!(spans, [format!("[提及{MARKER}]"), "[提及Agent]".into()]);
        let mut sent = json!({"message":[{"type":"at","data":{"qq":"1001"}},{"type":"text","data":{"text":"10"}},
            {"type":"text","data":{"text":"01 1001"}},{"type":"text","data":{"text":"2"}},{"type":"face","data":{"id":"1001"}}]});
        assert!(redact_sent(&mut sent, &names(&["1001"])));
        assert_eq!(
            sent["message"],
            json!([{"type":"at","data":{"qq":MARKER}},{"type":"text","data":{"text":MARKER}},
                {"type":"text","data":{"text":" 1001"}},{"type":"text","data":{"text":"2"}},{"type":"face","data":{"id":"1001"}}])
        );
    }

    #[test]
    fn a_receipt_loses_only_what_was_the_persons_when_it_was_written() {
        let stage = |platform: &str, native: &str, from, until| Held {
            stage: format!("{platform}{native}{from:?}"),
            platform: platform.into(),
            namespace: "n".into(),
            native: native.into(),
            account: "x".into(),
            from,
            until,
            only: false,
        };
        let held = [stage("qq", "1001", None, Some(200))];
        let others = [
            stage("qq", "1001", Some(200), None),
            stage("telegram", "1001", Some(150), None),
        ];
        let at = |platform, at| !numbers_at(&held, &others, platform, at).is_empty();
        assert!(at(None, Some(100)));
        assert!(!at(None, Some(160)));
        assert!(at(Some("qq"), Some(160)));
        assert!(!at(Some("telegram"), Some(100)));
        assert!(!at(Some("qq"), Some(200)));
        assert!(!at(Some("qq"), None));
        assert!(!numbers_at(&held, &[], None, None).is_empty());
        let mut result = json!({"revision":1001,"result_revision":"1001","user_id":1001,"note":"问 1001",
            "accounts":[{"platform":"telegram","native":"1001"},{"platform":"qq","native":"1001"}]});
        redact_field("result", &mut result, None, &|p| {
            numbers_at(&held, &others, p, Some(100))
        });
        assert_eq!(
            result,
            json!({"revision":1001,"result_revision":"1001","user_id":MARKER,"note":format!("问 {MARKER}"),
                "accounts":[{"platform":"telegram","native":"1001"},{"platform":"qq","native":MARKER}]})
        );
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
            stage: "s".into(),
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
