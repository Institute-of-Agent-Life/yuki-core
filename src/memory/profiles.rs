//! Layered memory P4 person profiles (upstream 0164, 0166; #692, #694, #703).
//!
//! Each person root has at most one public and one private profile, owned by that person's ID as written and
//! never by a name. A version is a whole snapshot of the entries and the topics written in one pass; versions
//! are appended, and only an erasure rewrites one (0074). Whether a fact may be cited is judged from the facts
//! and their evidence every time: at a write, at render, and in the program cleanup Dream's finish runs, so a
//! fact that fails leaves the prompt at the next turn whatever a stored version says. A group shows the public
//! profiles of the members its list names, which Dream's finish picks from the messages since the previous run.
use super::layers::{self, Fact, Origin, Scope};
use crate::Result;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Row, SqliteConnection};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

mod selection;
/// IDs shown per rendered entry; every ID is checked.
const SHOWN_IDS: usize = 2;
const MAX_MEMBERS: usize = 5;
const MEMBER_ENTRIES: usize = 5;
const TOPICS_LINE: &str = "- 可查话题：";
const GROUP_TITLE: &str = "[群成员画像]";
const DAY_MS: i64 = 86_400_000;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Audience {
    Public,
    Private,
}
impl Audience {
    const BOTH: [Audience; 2] = [Audience::Public, Audience::Private];
    fn as_str(self) -> &'static str {
        match self {
            Audience::Public => "public",
            Audience::Private => "private",
        }
    }
    fn parse(value: &str) -> Result<Self> {
        match value {
            "public" => Ok(Audience::Public),
            "private" => Ok(Audience::Private),
            _ => Err(format!("unknown profile audience {value}").into()),
        }
    }
    fn title(self) -> &'static str {
        match self {
            Audience::Public => "[对方·公共画像]",
            Audience::Private => "[对方·私聊画像]",
        }
    }
}

/// One profile line: an optional fixed section, its text, and every fact it rests on, in its own order.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Entry {
    section: Option<String>,
    text: String,
    fact_ids: Vec<i64>,
    /// Every fact the cited ones replaced on the way to them, ascending: the text came from those too, so
    /// erasing any of them takes the entry from the version (K10). The store keeps it; a write names none.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    predecessors: Vec<i64>,
}
/// A searchable topic: a short name and the facts it rests on; rendered without IDs.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Topic {
    text: String,
    fact_ids: Vec<i64>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    predecessors: Vec<i64>,
}
trait Cites: Clone {
    fn ids(&self) -> &[i64];
    fn predecessors(&self) -> &[i64];
    fn cite(&self, ids: Vec<i64>, predecessors: Vec<i64>) -> Self;
}
impl Cites for Entry {
    fn ids(&self) -> &[i64] {
        &self.fact_ids
    }
    fn predecessors(&self) -> &[i64] {
        &self.predecessors
    }
    fn cite(&self, fact_ids: Vec<i64>, predecessors: Vec<i64>) -> Self {
        Entry {
            fact_ids,
            predecessors,
            ..self.clone()
        }
    }
}
impl Cites for Topic {
    fn ids(&self) -> &[i64] {
        &self.fact_ids
    }
    fn predecessors(&self) -> &[i64] {
        &self.predecessors
    }
    fn cite(&self, fact_ids: Vec<i64>, predecessors: Vec<i64>) -> Self {
        Topic {
            fact_ids,
            predecessors,
            ..self.clone()
        }
    }
}

/// What one version holds: the entries and the topics written in the same pass.
#[derive(Clone, Debug, Default, PartialEq)]
struct Content {
    entries: Vec<Entry>,
    topics: Vec<Topic>,
}
impl Content {
    /// The lines that rest only on facts that `pass`, and the others.
    fn split(self, pass: impl Fn(i64) -> bool) -> (Self, Self) {
        let (entries, more) = self
            .entries
            .into_iter()
            .partition(|e| e.fact_ids.iter().all(|n| pass(*n)));
        let (topics, rest) = self
            .topics
            .into_iter()
            .partition(|t| t.fact_ids.iter().all(|n| pass(*n)));
        let others = Content {
            entries: more,
            topics: rest,
        };
        (Content { entries, topics }, others)
    }
    fn add(&mut self, other: Self) {
        self.entries.extend(other.entries);
        for topic in other.topics {
            if !self.topics.iter().any(|t| t.text == topic.text) {
                self.topics.push(topic);
            }
        }
    }
    fn ids(&self) -> impl Iterator<Item = i64> + '_ {
        self.entries
            .iter()
            .flat_map(|e| e.ids())
            .chain(self.topics.iter().flat_map(|t| t.ids()))
            .copied()
    }
    /// The cited IDs and every predecessor they came by: what judging a stored version reads.
    fn chain_ids(&self) -> impl Iterator<Item = i64> + '_ {
        self.ids().chain(
            self.entries
                .iter()
                .flat_map(|e| e.predecessors())
                .chain(self.topics.iter().flat_map(|t| t.predecessors()))
                .copied(),
        )
    }
}

/// A profile rule a write broke, by its upstream code.
#[derive(Debug)]
struct Refused {
    code: &'static str,
    detail: String,
}
impl std::fmt::Display for Refused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.detail.is_empty() {
            f.write_str(self.code)
        } else {
            write!(f, "{}: {}", self.code, self.detail)
        }
    }
}
impl std::error::Error for Refused {}
fn refused(code: &'static str, detail: impl ToString) -> Box<dyn std::error::Error + Send + Sync> {
    Box::new(Refused {
        code,
        detail: detail.to_string(),
    })
}
fn code(error: &(dyn std::error::Error + Send + Sync + 'static)) -> Option<&'static str> {
    error.downcast_ref::<Refused>().map(|r| r.code)
}
/// Every code an owner's write is refused by. Each is decided by the request and the store as they stood when
/// it was admitted, so it stays the request's failed receipt and replays for the same request ID.
const REFUSALS: &[&str] = &[
    "empty_text",
    "empty_facts",
    "duplicate_facts",
    "empty_topic",
    "duplicate_topic",
    "empty_reason",
    "unavailable_fact",
    "unknown_person",
    "merged_person",
    "unknown_version",
    "unknown_space",
    "no_members",
    "too_many_members",
    "duplicate_member",
    "inactive_member",
    "signature_changed",
];
/// An owner write's error as its receipt keeps it: a refusal by its code alone, a stale version as the control
/// domain's own `version_conflict`; any other error unchanged.
pub(crate) fn receipt_error(
    error: Box<dyn std::error::Error + Send + Sync>,
) -> Box<dyn std::error::Error + Send + Sync> {
    match code(error.as_ref()) {
        Some("version_changed") => "version_conflict".into(),
        Some(c) => c.into(),
        None => error,
    }
}
pub(crate) fn refusal(reason: &str) -> bool {
    REFUSALS.contains(&reason)
}

fn fold(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}
fn unique(ids: &[i64]) -> bool {
    ids.iter().collect::<HashSet<_>>().len() == ids.len()
}
/// The structural rules (upstream validate_entries/validate_topics): the content with whitespace folded.
fn validate(entries: &[Entry], topics: &[Topic], reason: &str) -> Result<Content> {
    let mut checked = Content::default();
    for e in entries {
        let text = fold(&e.text);
        if text.is_empty() {
            return Err(refused("empty_text", ""));
        }
        if e.fact_ids.is_empty() {
            return Err(refused("empty_facts", text));
        }
        if !unique(&e.fact_ids) {
            return Err(refused("duplicate_facts", text));
        }
        checked.entries.push(Entry {
            section: e
                .section
                .as_deref()
                .map(fold)
                .filter(|text| !text.is_empty()),
            text,
            fact_ids: e.fact_ids.clone(),
            predecessors: vec![],
        });
    }
    for t in topics {
        let text = fold(&t.text);
        if text.is_empty() {
            return Err(refused("empty_topic", ""));
        }
        if checked.topics.iter().any(|x| x.text == text) {
            return Err(refused("duplicate_topic", text));
        }
        if t.fact_ids.is_empty() {
            return Err(refused("empty_facts", text));
        }
        if !unique(&t.fact_ids) {
            return Err(refused("duplicate_facts", text));
        }
        checked.topics.push(Topic {
            text,
            fact_ids: t.fact_ids.clone(),
            predecessors: vec![],
        });
    }
    if reason.trim().is_empty() {
        return Err(refused("empty_reason", ""));
    }
    Ok(checked)
}

/// SHA-256 of the fact numbers, ascending, joined by commas.
fn signature(numbers: &[i64]) -> String {
    let mut sorted = numbers.to_vec();
    sorted.sort_unstable();
    let joined = sorted
        .iter()
        .map(i64::to_string)
        .collect::<Vec<_>>()
        .join(",");
    format!("{:x}", Sha256::digest(joined))
}
/// The signature of facts at the wording each has: a number alone for one that says what it first said, and otherwise
/// with the version of its text, so that a correction asks for the profile again.
fn signed(facts: &[(i64, i64)]) -> String {
    if facts.iter().all(|(_, wording)| *wording == 1) {
        return signature(&numbers(facts));
    }
    let mut sorted = facts.to_vec();
    sorted.sort_unstable();
    let joined: Vec<String> = sorted
        .iter()
        .map(|(n, wording)| {
            if *wording == 1 {
                n.to_string()
            } else {
                format!("{n}:{wording}")
            }
        })
        .collect();
    format!("{:x}", Sha256::digest(joined.join(",")))
}
/// How many people's facts are read at once.
const PEOPLE: usize = 50;
/// Facts by number, each with the version of its text.
type Worded = Vec<(i64, i64)>;
fn numbers(facts: &[(i64, i64)]) -> Vec<i64> {
    facts.iter().map(|(n, _)| *n).collect()
}

/// Whether `root`'s profile for `aud` may cite this fact now (upstream §6): a person fact of that root under the
/// resident conditions; public, with a direct event of some group and no row from another person's private
/// chat, where a group's row that only came with a memory joined to this one does not count: these words were never said
/// there; private, not explicit (those show on their own) and every row from the person's own private chat.
/// A row is judged by whom it belonged to when written: its chat's counterpart and its author, as recorded,
/// are the fact's subject as written. A merge brings the facts of the person merged along, each still judged by that
/// person's own chat, and makes no one's earlier private chat the root's own.
fn usable(f: &Fact, root: &str, aud: Audience, evidence: &[Origin]) -> bool {
    let own = |o: &Origin| {
        o.private
            && f.subject.is_some()
            && o.person == f.subject
            && o.author
                .as_ref()
                .is_none_or(|a| f.subject.as_ref() == Some(a))
    };
    let foreign = |o: &Origin| o.private && !own(o);
    f.resident
        && f.scope == "person"
        && f.subject_root.as_deref() == Some(root)
        && match aud {
            Audience::Public => {
                evidence.iter().any(|o| o.direct && !o.private && !o.joined)
                    && !evidence.iter().any(foreign)
            }
            Audience::Private => !f.explicit && evidence.iter().all(own),
        }
}

/// The facts each root's two profiles may cite now, ascending, each with the version of its text.
async fn available(
    conn: &mut SqliteConnection,
    roots: &BTreeSet<String>,
) -> Result<HashMap<(String, Audience), Worded>> {
    let mut found: HashMap<(String, Audience), Worded> = roots
        .iter()
        .flat_map(|r| Audience::BOTH.map(|a| ((r.clone(), a), vec![])))
        .collect();
    if roots.is_empty() {
        return Ok(found);
    }
    let facts = layers::load(
        conn,
        layers::DEFAULT_ZONE,
        Scope::Persons(roots.iter().cloned().collect()),
    )
    .await?;
    let evidence = layers::origins(conn, facts.keys().copied()).await?;
    let mut numbers: Vec<i64> = facts.keys().copied().collect();
    numbers.sort_unstable();
    for n in numbers {
        let f = &facts[&n];
        let Some(root) = f.subject_root.as_ref().filter(|r| roots.contains(*r)) else {
            continue;
        };
        for aud in Audience::BOTH {
            if usable(f, root, aud, evidence.get(&n).map_or(&[][..], |e| e)) {
                found
                    .entry((root.clone(), aud))
                    .or_default()
                    .push((n, f.wording));
            }
        }
    }
    Ok(found)
}

/// Cited IDs resolved to their active successors, with what judging them needs (upstream §7.4): each chain's
/// walked IDs and which of them are erased, since a chain through an erased fact carries its text (K10).
struct Cited {
    facts: HashMap<i64, Fact>,
    current: HashMap<i64, (i64, bool, Vec<i64>)>,
    evidence: HashMap<i64, Vec<Origin>>,
    erased: HashSet<i64>,
}
/// One list checked: what passes, with IDs mapped to their successors, every failing ID, and each mapping.
struct Checked<T> {
    kept: Vec<T>,
    failed: BTreeSet<i64>,
    replaced: BTreeMap<i64, i64>,
}
impl Cited {
    async fn load(conn: &mut SqliteConnection, ids: impl IntoIterator<Item = i64>) -> Result<Self> {
        let listed: Vec<i64> = ids
            .into_iter()
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect();
        let mut facts = HashMap::new();
        let current =
            layers::chains(conn, layers::DEFAULT_ZONE, &listed, &mut facts, false).await?;
        let evidence = layers::origins(conn, current.values().map(|(n, _, _)| *n)).await?;
        let walked: BTreeSet<i64> = listed
            .iter()
            .copied()
            .chain(
                current
                    .values()
                    .flat_map(|(_, _, path)| path.iter().copied()),
            )
            .collect();
        let erased = sqlx::query_scalar::<_, i64>(
            "SELECT number FROM memory_facts WHERE status='erased' AND number IN(SELECT value FROM json_each(?))",
        )
        .bind(serde_json::to_string(&walked)?)
        .fetch_all(&mut *conn)
        .await?
        .into_iter()
        .collect();
        Ok(Self {
            facts,
            current,
            evidence,
            erased,
        })
    }
    /// The active fact an ID stands for now, and the IDs it came by, if the profile may cite it: no fact on the
    /// way is erased.
    fn pass(&self, id: i64, root: &str, aud: Audience) -> Option<(i64, &[i64])> {
        let (n, _, path) = self.current.get(&id)?;
        if self.erased.contains(&id) || path.iter().any(|p| self.erased.contains(p)) {
            return None;
        }
        let f = self.facts.get(n)?;
        usable(f, root, aud, self.evidence.get(n).map_or(&[][..], |e| e)).then_some((*n, &path[..]))
    }
    /// An item passes only if every ID does: a failing ID drops the whole item, never part of it.
    fn check<T: Cites>(&self, items: &[T], root: &str, aud: Audience) -> Checked<T> {
        let mut out = Checked {
            kept: vec![],
            failed: BTreeSet::new(),
            replaced: BTreeMap::new(),
        };
        for item in items {
            let passed: Vec<Option<(i64, &[i64])>> = item
                .ids()
                .iter()
                .map(|&id| self.pass(id, root, aud))
                .collect();
            if passed.iter().any(Option::is_none) {
                out.failed.extend(
                    item.ids()
                        .iter()
                        .zip(&passed)
                        .filter(|(_, p)| p.is_none())
                        .map(|(id, _)| *id),
                );
                continue;
            }
            if let Some(&gone) = item
                .predecessors()
                .iter()
                .find(|p| self.erased.contains(*p))
            {
                out.failed.insert(gone);
                continue;
            }
            let mut mapped = vec![];
            let mut came_by: BTreeSet<i64> = item.predecessors().iter().copied().collect();
            for (&id, (n, path)) in item.ids().iter().zip(passed.into_iter().flatten()) {
                if n != id {
                    out.replaced.insert(id, n);
                }
                if !mapped.contains(&n) {
                    mapped.push(n);
                }
                came_by.extend(path);
            }
            came_by.retain(|p| !mapped.contains(p));
            out.kept
                .push(item.cite(mapped, came_by.into_iter().collect()));
        }
        out
    }
    /// Never render an unpublished successor using the wording of its
    /// predecessor, nor a fact corrected since the last publication using the
    /// wording it had. Dream cleanup records remapped IDs in a new revision.
    fn published(&self, content: &Content, root: &str, aud: Audience) -> Content {
        let mut visible = content.clone();
        let unchanged = |id: &i64| {
            self.current.get(id).is_some_and(|(next, _, _)| next == id)
                && self.facts.get(id).is_some_and(|f| f.published)
        };
        visible
            .entries
            .retain(|entry| entry.ids().iter().all(unchanged));
        visible
            .topics
            .retain(|topic| topic.ids().iter().all(unchanged));
        self.content(&visible, root, aud).0
    }

    fn content(
        &self,
        c: &Content,
        root: &str,
        aud: Audience,
    ) -> (Content, BTreeSet<i64>, BTreeMap<i64, i64>) {
        let entries = self.check(&c.entries, root, aud);
        let topics = self.check(&c.topics, root, aud);
        let mut failed = entries.failed;
        failed.extend(topics.failed);
        let mut replaced = entries.replaced;
        replaced.extend(topics.replaced);
        (
            Content {
                entries: entries.kept,
                topics: topics.kept,
            },
            failed,
            replaced,
        )
    }
}

fn line(e: &Entry) -> String {
    let section = e
        .section
        .as_ref()
        .map_or_else(String::new, |s| format!("[{s}] "));
    let shown = e
        .fact_ids
        .iter()
        .take(SHOWN_IDS)
        .map(i64::to_string)
        .collect::<Vec<_>>()
        .join(",");
    format!("- {section}{}（fact:{shown}）", e.text)
}
fn topics_line(topics: &[Topic]) -> String {
    TOPICS_LINE.to_owned()
        + &topics
            .iter()
            .map(|t| t.text.as_str())
            .collect::<Vec<_>>()
            .join("、")
}

/// A stored snapshot; one the reader cannot decode is refused by a fixed code, since the decoder's message
/// would carry the row's text.
fn decode(entries: &str, topics: &str) -> Result<Content> {
    match (serde_json::from_str(entries), serde_json::from_str(topics)) {
        (Ok(entries), Ok(topics)) => {
            let content = Content { entries, topics };
            if content.entries.iter().any(|e| e.fact_ids.is_empty())
                || content.topics.iter().any(|t| t.fact_ids.is_empty())
            {
                return Err(refused("profile_snapshot_invalid", ""));
            }
            Ok(content)
        }
        _ => Err(refused("profile_snapshot_invalid", "")),
    }
}
/// A failure as a log line may name it: a profile rule's code, never a value.
pub(super) fn failure(error: &(dyn std::error::Error + Send + Sync + 'static)) -> &'static str {
    code(error).unwrap_or("internal")
}
/// The facts one version of a profile cites whose text is no longer what the version was written from.
async fn stale(
    conn: &mut SqliteConnection,
    person: &str,
    aud: Audience,
    version: i64,
) -> Result<HashSet<i64>> {
    let found: Vec<i64> = sqlx::query_scalar(&format!(
        "SELECT c.fact FROM memory_profile_cites c JOIN memory_facts f ON f.number=c.fact JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
         WHERE c.person=? AND c.audience=? AND c.version=? AND v.body IS NOT NULL AND c.wording<>{}",
        layers::WORDING
    ))
    .bind(person)
    .bind(aud.as_str())
    .bind(version)
    .fetch_all(conn)
    .await?;
    Ok(found.into_iter().collect())
}
/// A correction of `fact` was taken back: what was written from its text, the first revision that said it later than
/// `after` and up to `through`, leaves every version that rests on it, with the reasons that may quote it. Nothing that
/// is forgotten later would find it there any more.
pub(super) async fn uncorrected(
    conn: &mut SqliteConnection,
    fact: i64,
    after: i64,
    through: i64,
) -> Result<()> {
    let rows: Vec<(String, String, i64)> = sqlx::query_as(
        "SELECT person,audience,version FROM memory_profile_cites WHERE fact=? AND wording>? AND wording<=? ORDER BY person,audience,version",
    )
    .bind(fact)
    .bind(after)
    .bind(through)
    .fetch_all(&mut *conn)
    .await?;
    for (person, audience, version) in rows {
        let aud = Audience::parse(&audience)?;
        let Some(mut content) = content_at(conn, &person, aud, version).await? else {
            continue;
        };
        content
            .entries
            .retain(|e| !e.fact_ids.contains(&fact) && !e.predecessors.contains(&fact));
        content
            .topics
            .retain(|t| !t.fact_ids.contains(&fact) && !t.predecessors.contains(&fact));
        sqlx::query("UPDATE memory_profile_versions SET entries=?,topics=? WHERE person=? AND audience=? AND version=?")
            .bind(serde_json::to_string(&content.entries)?)
            .bind(serde_json::to_string(&content.topics)?)
            .bind(&person)
            .bind(&audience)
            .bind(version)
            .execute(&mut *conn)
            .await?;
        // The next edit may quote the line it removed.
        sqlx::query("UPDATE memory_profile_versions SET reason='（回滚已清除）' WHERE person=? AND audience=? AND version IN(?3,?3+1)")
            .bind(&person)
            .bind(&audience)
            .bind(version)
            .execute(&mut *conn)
            .await?;
        sqlx::query("DELETE FROM memory_profile_cites WHERE person=? AND audience=? AND version=? AND fact=?")
            .bind(&person)
            .bind(&audience)
            .bind(version)
            .bind(fact)
            .execute(&mut *conn)
            .await?;
    }
    Ok(())
}
/// Record which text of each fact a version rests on. The program's own version keeps, for the facts the one before it
/// cited, what was recorded then: it has written nothing new about them.
async fn cite(
    conn: &mut SqliteConnection,
    person: &str,
    aud: Audience,
    version: i64,
    content: &Content,
    before: Option<(i64, &Content)>,
) -> Result<()> {
    let known: HashSet<i64> = before.iter().flat_map(|(_, c)| c.ids()).collect();
    if let Some((earlier, _)) = before {
        sqlx::query("INSERT OR REPLACE INTO memory_profile_cites(person,audience,version,fact,wording)
            SELECT person,audience,?1,fact,wording FROM memory_profile_cites WHERE person=?2 AND audience=?3 AND version=?4")
            .bind(version).bind(person).bind(aud.as_str()).bind(earlier).execute(&mut *conn).await?;
    }
    let new: Vec<i64> = content.ids().filter(|n| !known.contains(n)).collect();
    sqlx::query(&format!(
        "INSERT OR REPLACE INTO memory_profile_cites(person,audience,version,fact,wording)
         SELECT ?1,?2,?3,f.number,{} FROM memory_facts f JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
         WHERE f.number IN(SELECT value FROM json_each(?4))",
        layers::WORDING
    ))
    .bind(person)
    .bind(aud.as_str())
    .bind(version)
    .bind(serde_json::to_string(&new)?)
    .execute(conn)
    .await?;
    Ok(())
}
/// The last published content of each named root's profiles, or only of their profiles for `only`, without the lines
/// that rest on a text corrected since they were written.
async fn stored(
    conn: &mut SqliteConnection,
    roots: &[String],
    only: Option<Audience>,
) -> Result<HashMap<(String, Audience), Content>> {
    let mut found = HashMap::new();
    for r in sqlx::query("SELECT p.person,p.audience,v.version,v.entries,v.topics FROM memory_profiles p JOIN memory_profile_versions v
        ON v.person=p.person AND v.audience=p.audience AND v.version=coalesce(p.prompt_before_version,p.version) WHERE p.person IN(SELECT value FROM json_each(?1))
        AND (?2 IS NULL OR p.audience=?2)")
        .bind(serde_json::to_string(roots)?).bind(only.map(Audience::as_str)).fetch_all(&mut *conn).await?
    {
        let person: String = r.try_get("person")?;
        let aud = Audience::parse(r.try_get("audience")?)?;
        let old = stale(conn, &person, aud, r.try_get("version")?).await?;
        let content = decode(r.try_get("entries")?, r.try_get("topics")?)?;
        let (content, _) = content.split(|n| !old.contains(&n));
        found.insert((person, aud), content);
    }
    Ok(found)
}
async fn content_at(
    conn: &mut SqliteConnection,
    person: &str,
    aud: Audience,
    version: i64,
) -> Result<Option<Content>> {
    let row: Option<(String, String)> = sqlx::query_as(
        "SELECT entries,topics FROM memory_profile_versions WHERE person=? AND audience=? AND version=?",
    )
    .bind(person)
    .bind(aud.as_str())
    .bind(version)
    .fetch_optional(&mut *conn)
    .await?;
    row.map(|(e, t)| decode(&e, &t)).transpose()
}

/// What a turn shows of profiles, and every fact ID those lines rest on.
#[derive(Default)]
pub(super) struct Rendered {
    pub(super) lines: Vec<String>,
    pub(super) fact_ids: Vec<i64>,
}
/// The private chat with `root`: its public profile, then its private one, every passing entry and topic.
pub(super) async fn private_lines(conn: &mut SqliteConnection, root: &str) -> Result<Rendered> {
    let stored = stored(conn, &[root.to_owned()], None).await?;
    let cited = Cited::load(conn, stored.values().flat_map(Content::chain_ids)).await?;
    let mut out = Rendered {
        lines: vec![],
        fact_ids: vec![],
    };
    for aud in Audience::BOTH {
        let Some(c) = stored.get(&(root.to_owned(), aud)) else {
            continue;
        };
        let shown = cited.published(c, root, aud);
        if shown.entries.is_empty() && shown.topics.is_empty() {
            continue;
        }
        out.lines.push(aud.title().into());
        out.lines.extend(shown.entries.iter().map(line));
        if !shown.topics.is_empty() {
            out.lines.push(topics_line(&shown.topics));
        }
        out.fact_ids.extend(shown.ids());
    }
    Ok(out)
}
/// A group: the public profile of each member its list names, in list order, the first passing entries of
/// each and its topics. A member merged after the list was written shows once, under the root, with every ID
/// merged into it; a disabled or forgotten member, or one with nothing passing, shows nothing.
pub(super) async fn group_lines(conn: &mut SqliteConnection, space: &str) -> Result<Rendered> {
    let mut roots: Vec<String> = vec![];
    for root in sqlx::query_scalar::<_, String>(
        "WITH members(person,position) AS(
            SELECT person,position FROM memory_space_members WHERE space=?1
              AND NOT EXISTS(SELECT 1 FROM memory_prompt_members WHERE space=?1)
            UNION ALL SELECT j.value,j.key FROM memory_prompt_members m,json_each(m.person_ids) j WHERE m.space=?1
        )
        SELECT r.id FROM members m JOIN persons p ON p.id=m.person
        JOIN persons r ON r.id=coalesce(p.current_root,p.id) WHERE r.enabled
        AND NOT EXISTS(SELECT 1 FROM forgotten_people WHERE person=r.id) ORDER BY m.position",
    )
    .bind(space)
    .fetch_all(&mut *conn)
    .await?
    {
        if !roots.contains(&root) {
            roots.push(root);
        }
    }
    let mut out = Rendered {
        lines: vec![],
        fact_ids: vec![],
    };
    if roots.is_empty() {
        return Ok(out);
    }
    // A group shows public profiles only, so a private snapshot is never read here.
    let stored = stored(conn, &roots, Some(Audience::Public)).await?;
    let cited = Cited::load(conn, stored.values().flat_map(Content::chain_ids)).await?;
    let mut names: HashMap<String, String> = HashMap::new();
    let mut merged: HashMap<String, Vec<String>> = HashMap::new();
    for (id, name, into) in sqlx::query_as::<_, (String, String, Option<String>)>("SELECT id,name,current_root FROM persons
        WHERE id IN(SELECT value FROM json_each(?1)) OR current_root IN(SELECT value FROM json_each(?1)) ORDER BY id")
        .bind(serde_json::to_string(&roots)?).fetch_all(&mut *conn).await?
    {
        match into {
            Some(root) => merged.entry(root).or_default().push(id),
            None => {
                names.insert(id, fold(&name));
            }
        }
    }
    for root in &roots {
        let Some(c) = stored.get(&(root.clone(), Audience::Public)) else {
            continue;
        };
        let mut shown = cited.published(c, root, Audience::Public);
        shown.entries.truncate(MEMBER_ENTRIES);
        if shown.entries.is_empty() && shown.topics.is_empty() {
            continue;
        }
        if out.lines.is_empty() {
            out.lines.push(GROUP_TITLE.into());
        }
        let also = merged.get(root).map_or_else(String::new, |ids| {
            "；同一人另有 ".to_owned()
                + &ids
                    .iter()
                    .map(|id| format!("person:{id}"))
                    .collect::<Vec<_>>()
                    .join("、")
        });
        out.lines.push(format!(
            "· {}（person:{root}{also}）",
            names.get(root).map_or("", String::as_str)
        ));
        out.lines.extend(shown.entries.iter().map(line));
        if !shown.topics.is_empty() {
            out.lines.push(topics_line(&shown.topics));
        }
        out.fact_ids.extend(shown.ids());
    }
    Ok(out)
}

// ------------------------------------------------------------------ store

struct Profile {
    version: i64,
    signature: Option<String>,
    attempted_at: Option<String>,
    locked: bool,
}
async fn profile(
    conn: &mut SqliteConnection,
    person: &str,
    aud: Audience,
) -> Result<Option<Profile>> {
    let row = sqlx::query(
        "SELECT version,signature,attempted_at,locked FROM memory_profiles WHERE person=? AND audience=?",
    )
    .bind(person)
    .bind(aud.as_str())
    .fetch_optional(&mut *conn)
    .await?;
    row.map(|r| {
        Ok(Profile {
            version: r.try_get("version")?,
            signature: r.try_get("signature")?,
            attempted_at: r.try_get("attempted_at")?,
            locked: r.try_get("locked")?,
        })
    })
    .transpose()
}
async fn ensure(conn: &mut SqliteConnection, person: &str, aud: Audience) -> Result<Profile> {
    let at = layers::now();
    sqlx::query("INSERT OR IGNORE INTO memory_profiles(person,audience,created_at,updated_at) VALUES(?,?,?,?)")
        .bind(person)
        .bind(aud.as_str())
        .bind(&at)
        .bind(&at)
        .execute(&mut *conn)
        .await?;
    profile(conn, person, aud)
        .await?
        .ok_or_else(|| "profile row missing".into())
}

/// A person a profile is stored under: the ID as given, which must name a person; no name is looked up.
struct Owner {
    id: String,
    root: String,
    forgotten: bool,
}
impl Owner {
    async fn of(conn: &mut SqliteConnection, id: &str) -> Result<Self> {
        let (root, forgotten): (String, bool) = sqlx::query_as("SELECT coalesce(current_root,id),EXISTS(SELECT 1 FROM forgotten_people f WHERE f.person=persons.id) FROM persons WHERE id=?")
            .bind(id).fetch_optional(&mut *conn).await?.ok_or_else(|| refused("unknown_person", id))?;
        Ok(Owner {
            id: id.into(),
            root,
            forgotten,
        })
    }
    /// Only a current root's profiles change; a merged-away person's stay as its own history.
    fn writable(&self) -> Result<()> {
        if self.forgotten {
            return Err(refused("unknown_person", &self.id));
        }
        if self.root != self.id {
            return Err(refused("merged_person", &self.id));
        }
        Ok(())
    }
}

/// How one version is written.
struct Write<'a> {
    source: &'static str,
    reason: &'a str,
    run: Option<&'a str>,
    signature: Option<&'a str>,
    attempted: bool,
    lock: Option<bool>,
}
/// The next version when the content differs from the current one, compared against the version the caller
/// read; the signature, attempt time and lock are stored either way when given.
async fn commit(
    conn: &mut SqliteConnection,
    person: &str,
    aud: Audience,
    expected: i64,
    content: &Content,
    w: Write<'_>,
) -> Result<(i64, bool)> {
    let row = ensure(conn, person, aud).await?;
    if row.version != expected {
        return Err(refused("version_changed", row.version));
    }
    let current = content_at(conn, person, aud, row.version)
        .await?
        .unwrap_or_default();
    let written = current != *content;
    let version = row.version + i64::from(written);
    let at = layers::now();
    let before = (w.source == "program").then_some((row.version, &current));
    if written {
        sqlx::query("INSERT INTO memory_profile_versions(person,audience,version,entries,topics,source,reason,run,created_at) VALUES(?,?,?,?,?,?,?,?,?)")
            .bind(person).bind(aud.as_str()).bind(version).bind(serde_json::to_string(&content.entries)?)
            .bind(serde_json::to_string(&content.topics)?).bind(w.source).bind(w.reason.trim()).bind(w.run).bind(&at)
            .execute(&mut *conn).await?;
    }
    if version > 0 && (written || before.is_none()) {
        cite(conn, person, aud, version, content, before).await?;
    }
    sqlx::query("UPDATE memory_profiles SET version=?,signature=coalesce(?,signature),attempted_at=CASE WHEN ? THEN ? ELSE attempted_at END,
        locked=coalesce(?,locked),updated_at=? WHERE person=? AND audience=?")
        .bind(version).bind(w.signature).bind(w.attempted).bind(&at).bind(w.lock).bind(&at).bind(person).bind(aud.as_str())
        .execute(&mut *conn).await?;
    Ok((version, written))
}
/// Record a call whose reply wrote nothing: the next run asks about others first.
pub(super) async fn tried(conn: &mut SqliteConnection, person: &str, audience: &str) -> Result<()> {
    attempted(conn, person, Audience::parse(audience)?).await
}
async fn attempted(conn: &mut SqliteConnection, person: &str, aud: Audience) -> Result<()> {
    ensure(conn, person, aud).await?;
    let at = layers::now();
    sqlx::query(
        "UPDATE memory_profiles SET attempted_at=?,updated_at=? WHERE person=? AND audience=?",
    )
    .bind(&at)
    .bind(&at)
    .bind(person)
    .bind(aud.as_str())
    .execute(conn)
    .await?;
    Ok(())
}

// ------------------------------------------------------------------ Dream

/// The messages a run counts: after the previous finished run's event mark through this run's, in admission
/// order (upstream counts from the previous run's start to this one's, so a clock step changes nothing here).
/// The previous run is the one before in run order, whatever its clock reads. One without a mark (finished
/// before reader 74) starts the window at the messages observed since it began, by their own observation
/// time, since an event's ID says nothing of when it was observed; with no previous run, at those observed in
/// the 24 hours before this one began. Exactly one of `after` and `since` is set.
struct Window {
    after: Option<i64>,
    since: Option<i64>,
    through: i64,
}
async fn window(conn: &mut SqliteConnection, run: &str) -> Result<Window> {
    let (through, began): (i64, i64) = sqlx::query_as(
        "SELECT coalesce(events,(SELECT coalesce(max(id),0) FROM events)),
        CAST(strftime('%s',started_at) AS INTEGER)*1000 FROM memory_dream_runs WHERE id=?",
    )
    .bind(run)
    .fetch_one(&mut *conn)
    .await?;
    let previous: Option<(Option<i64>, i64)> = sqlx::query_as(
        "SELECT events,CAST(strftime('%s',started_at) AS INTEGER)*1000
        FROM memory_dream_runs WHERE status IN('completed','partial_failed')
        AND rowid<(SELECT rowid FROM memory_dream_runs WHERE id=?) ORDER BY rowid DESC LIMIT 1",
    )
    .bind(run)
    .fetch_optional(&mut *conn)
    .await?;
    let (after, since) = match previous {
        Some((Some(mark), _)) => (Some(mark.min(through)), None),
        Some((None, started)) => (None, Some(started)),
        None => (None, Some(began - DAY_MS)),
    };
    Ok(Window {
        after,
        since,
        through,
    })
}
/// Each group's top members in the window (person messages by enabled persons, counted under their roots;
/// count descending, then root ID), and the roots with a private message. A marked window reads only its ID
/// range; one by observation time, which only a run with no marked run before it uses, reads every event
/// through this run's mark.
async fn ranking(
    conn: &mut SqliteConnection,
    w: &Window,
) -> Result<(BTreeMap<String, Vec<String>>, BTreeSet<String>)> {
    let rows: Vec<(String, Option<String>, String, i64)> = sqlx::query_as("SELECT n.scope,n.space,r.id,count(*) FROM events e
        JOIN entries n ON n.id=e.entry_id JOIN persons p ON p.id=e.raw_actor AND p.enabled
        JOIN persons r ON r.id=coalesce(p.current_root,p.id) AND r.enabled
        WHERE e.id>coalesce(?1,0) AND e.id<=?2 AND (?1 IS NOT NULL OR e.observed_at>=?3)
        AND json_extract(e.envelope,'$.kind')='message'
        AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id) GROUP BY n.scope,n.space,r.id")
        .bind(w.after).bind(w.through).bind(w.since).fetch_all(&mut *conn).await?;
    let mut counts: BTreeMap<String, Vec<(i64, String)>> = BTreeMap::new();
    let mut private = BTreeSet::new();
    for (scope, space, root, count) in rows {
        match (scope.as_str(), space) {
            ("private", _) => {
                private.insert(root);
            }
            (_, Some(space)) => counts.entry(space).or_default().push((-count, root)),
            _ => {}
        }
    }
    let ranked: BTreeMap<String, Vec<String>> = counts
        .into_iter()
        .map(|(space, mut items)| {
            items.sort();
            (
                space,
                items
                    .into_iter()
                    .take(MAX_MEMBERS)
                    .map(|(_, r)| r)
                    .collect(),
            )
        })
        .collect();
    Ok((ranked, private))
}
async fn pinned(conn: &mut SqliteConnection) -> Result<HashSet<String>> {
    Ok(
        sqlx::query_scalar("SELECT DISTINCT space FROM memory_space_members WHERE source='owner'")
            .fetch_all(conn)
            .await?
            .into_iter()
            .collect(),
    )
}

/// Begin: the run's event mark, the lists its finish would publish, and the profiles due: unlocked ones of
/// members and private chatters whose available facts changed since they were last handled.
pub(super) async fn begin(conn: &mut SqliteConnection, run: &str) -> Result<Value> {
    sqlx::query(
        "UPDATE memory_dream_runs SET events=(SELECT coalesce(max(id),0) FROM events) WHERE id=?",
    )
    .bind(run)
    .execute(&mut *conn)
    .await?;
    let w = window(conn, run).await?;
    let (ranked, private) = ranking(conn, &w).await?;
    let pins = pinned(conn).await?;
    let picks: BTreeMap<String, Vec<String>> = ranked
        .into_iter()
        .filter(|(space, _)| !pins.contains(space))
        .collect();
    let mut public: BTreeSet<String> = sqlx::query_as::<_, (String, String)>("SELECT m.space,r.id FROM memory_space_members m
        JOIN persons p ON p.id=m.person JOIN persons r ON r.id=coalesce(p.current_root,p.id) WHERE r.enabled")
        .fetch_all(&mut *conn).await?.into_iter().filter(|(space, _)| !picks.contains_key(space)).map(|(_, r)| r).collect();
    public.extend(picks.values().flatten().cloned());
    public.extend(private.iter().cloned());
    let avail = available(conn, &public).await?;
    let mut due = vec![];
    for aud in Audience::BOTH {
        let roots = if aud == Audience::Public {
            &public
        } else {
            &private
        };
        for root in roots {
            let facts = &avail[&(root.clone(), aud)];
            if facts.is_empty() {
                continue;
            }
            let row = profile(conn, root, aud).await?;
            let sig = signed(facts);
            let facts = numbers(facts);
            if row
                .as_ref()
                .is_some_and(|r| r.locked || r.signature.as_deref() == Some(sig.as_str()))
            {
                continue;
            }
            due.push((
                row.as_ref().and_then(|r| r.attempted_at.clone()),
                root.clone(),
                aud,
                json!({"person_id":root,"audience":aud,"version":row.map_or(0, |r| r.version),"signature":sig,"facts":facts}),
            ));
        }
    }
    // Never attempted first, then the oldest attempt; a person's public profile before its private one.
    due.sort_by(|a, b| (a.0.is_some(), &a.0, &a.1, a.2).cmp(&(b.0.is_some(), &b.0, &b.1, b.2)));
    Ok(
        json!({"window":{"after":w.after,"since":w.since,"through":w.through},"members":picks,
        "due":due.into_iter().map(|d| d.3).collect::<Vec<_>>()}),
    )
}

/// Record what the profiles an import brought were written from: the text each fact had then, as far as its versions show
/// it. Without that it counts as today's, so that the line is shown until its fact changes.
async fn proven(conn: &mut SqliteConnection) -> Result<()> {
    sqlx::query(&format!(
        "INSERT OR IGNORE INTO memory_profile_cites(person,audience,version,fact,wording)
         SELECT p.person,p.audience,p.version,f.number,coalesce((SELECT min(w.revision) FROM memory_versions w WHERE w.fact=f.id AND w.body=(
            SELECT o.body FROM memory_versions o WHERE o.fact=f.id AND o.body IS NOT NULL AND julianday(o.created_at)<=julianday(p.created_at) ORDER BY o.revision DESC LIMIT 1)),{})
         FROM memory_profile_versions p,json_each(json_array(json(p.entries),json(p.topics))) part,json_each(part.value) e,
          json_each(CASE WHEN e.type='object' THEN e.value END,'$.fact_ids') n JOIN memory_facts f ON f.number=n.value
          JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
         WHERE NOT EXISTS(SELECT 1 FROM memory_profile_cites c WHERE c.person=p.person AND c.audience=p.audience AND c.version=p.version)",
        layers::WORDING
    ))
    .execute(conn)
    .await?;
    Ok(())
}
/// Count the profiles as made from the facts an import `brought`, for everybody who has no others the profile was not
/// made from: only something new is a reason to ask.
pub(super) async fn settled(conn: &mut SqliteConnection, brought: &HashSet<i64>) -> Result<()> {
    proven(conn).await?;
    let roots: Vec<String> = sqlx::query_scalar(
        "SELECT DISTINCT coalesce(p.current_root,p.id) FROM memory_upkeep_brought b JOIN memory_facts f ON f.id=b.fact JOIN persons p ON p.id=f.person ORDER BY 1",
    )
    .fetch_all(&mut *conn)
    .await?;
    for some in roots.chunks(PEOPLE) {
        let roots: BTreeSet<String> = some.iter().cloned().collect();
        for ((person, aud), facts) in available(conn, &roots).await? {
            if !facts.iter().any(|(n, _)| brought.contains(n)) {
                continue;
            }
            let own: Vec<(i64, i64)> = facts
                .iter()
                .copied()
                .filter(|(n, _)| !brought.contains(n))
                .collect();
            let row = profile(conn, &person, aud).await?;
            let made = row.is_some_and(|r| r.signature.as_deref() == Some(signed(&own).as_str()));
            if own.is_empty() || made {
                ensure(conn, &person, aud).await?;
                sqlx::query("UPDATE memory_profiles SET signature=? WHERE person=? AND audience=?")
                    .bind(signed(&facts))
                    .bind(&person)
                    .bind(aud.as_str())
                    .execute(&mut *conn)
                    .await?;
            }
        }
    }
    Ok(())
}

/// A profile the Dream call wrote, against the version and the available-fact signature it read; `profile`
/// None is a void call, which records only the attempt.
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Proposal {
    person_id: String,
    audience: Audience,
    base_version: i64,
    signature: String,
    profile: Option<Drafted>,
    /// Available facts the call was not shown: the lines resting on them stay as they are.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    unshown: Vec<i64>,
    /// Raw replies returned by the selection worker, at most one schema repair.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    responses: Vec<Value>,
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Drafted {
    entries: Vec<Entry>,
    topics: Vec<Topic>,
    reason: String,
}
/// A profile as it stands, for the call that may rewrite it: its live entries and topics, citing `offered` by position,
/// and every fact they rest on. A line resting on a `hidden` fact is left out.
pub(super) async fn shown(
    conn: &mut SqliteConnection,
    person: &str,
    audience: &str,
    offered: &[i64],
    hidden: impl Fn(i64) -> bool,
) -> Result<(Vec<Value>, Vec<Value>, Vec<i64>)> {
    let aud = Audience::parse(audience)?;
    let version = profile(conn, person, aud).await?.map_or(0, |r| r.version);
    let current = content_at(conn, person, aud, version)
        .await?
        .unwrap_or_default();
    let checked = Cited::load(conn, current.ids()).await?;
    let (live, _, _) = checked.content(&current, person, aud);
    let old = stale(conn, person, aud, version).await?;
    let (live, _) = live.split(|n| !hidden(n) && !old.contains(&n));
    let refs = |ids: &[i64]| -> Vec<String> {
        ids.iter()
            .filter_map(|id| offered.iter().position(|o| o == id))
            .map(|n| format!("f_{}", n + 1))
            .collect()
    };
    let entries = live
        .entries
        .iter()
        .enumerate()
        .map(|(n, e)| json!({"ref":format!("cur_{}", n + 1),"section":e.section,"text":e.text,"facts":refs(&e.fact_ids)}))
        .collect();
    let topics = live
        .topics
        .iter()
        .map(|t| json!({"text":t.text,"facts":refs(&t.fact_ids)}))
        .collect();
    Ok((entries, topics, live.ids().collect()))
}
/// Each proposal on its own: an owner's change or lock since the call read the profile leaves it whole, a
/// broken rule or a fact the profile may not cite records only the attempt.
pub(super) async fn propose(
    conn: &mut SqliteConnection,
    run: &str,
    proposals: &[Proposal],
) -> Result<Vec<Value>> {
    let mut out = vec![];
    for p in proposals {
        let head = json!({"person_id":p.person_id,"audience":p.audience});
        let result = dream_write(conn, run, p).await;
        let mut receipt = match result {
            Ok((version, written)) => {
                json!({"person_id":p.person_id,"audience":p.audience,"version":version,"written":written})
            }
            Err(e) => {
                let c = code(e.as_ref()).ok_or(e)?;
                if !matches!(
                    c,
                    "version_changed" | "locked" | "unknown_person" | "merged_person"
                ) {
                    attempted(conn, &p.person_id, p.audience).await?;
                }
                let mut v = head;
                v["code"] = json!(c);
                v
            }
        };
        if !p.responses.is_empty() {
            receipt["responses_received"] = json!(p.responses.len());
        }
        out.push(receipt);
    }
    Ok(out)
}
async fn dream_write(conn: &mut SqliteConnection, run: &str, p: &Proposal) -> Result<(i64, bool)> {
    Owner::of(conn, &p.person_id).await?.writable()?;
    let row = profile(conn, &p.person_id, p.audience).await?;
    let version = row.as_ref().map_or(0, |r| r.version);
    if version != p.base_version {
        return Err(refused("version_changed", version));
    }
    if row.as_ref().is_some_and(|r| r.locked) {
        return Err(refused("locked", ""));
    }
    let roots = BTreeSet::from([p.person_id.clone()]);
    let facts = available(conn, &roots)
        .await?
        .remove(&(p.person_id.clone(), p.audience))
        .unwrap_or_default();
    let sig = signed(&facts);
    let facts = numbers(&facts);
    if sig != p.signature {
        return Err(refused("signature_changed", ""));
    }
    let (content, reason, complete) = match (&p.profile, p.responses.is_empty()) {
        (None, true) => {
            attempted(conn, &p.person_id, p.audience).await?;
            return Ok((version, false));
        }
        (Some(d), true) => (
            validate(&d.entries, &d.topics, &d.reason)?,
            d.reason.clone(),
            true,
        ),
        (Some(_), false) => return Err(refused("ambiguous_profile_input", "")),
        (None, false) => {
            let current = content_at(conn, &p.person_id, p.audience, version)
                .await?
                .unwrap_or_default();
            let checked = Cited::load(conn, current.ids()).await?;
            let (live, _, _) = checked.content(&current, &p.person_id, p.audience);
            // A line written from a text corrected since goes: the reply was given the new one.
            let old = stale(conn, &p.person_id, p.audience, version).await?;
            let (live, _) = live.split(|n| !old.contains(&n));
            let asked = |n: i64| !p.unshown.contains(&n);
            let offered: Vec<i64> = facts.iter().copied().filter(|n| asked(*n)).collect();
            let (live, stays) = live.split(asked);
            let mut reply = selection::check(&p.responses, &offered, live)?;
            reply.content.add(stays);
            (reply.content, reply.reason, reply.complete)
        }
    };
    let missing: BTreeSet<i64> = content.ids().filter(|n| !facts.contains(n)).collect();
    if !missing.is_empty() {
        return Err(refused("unavailable_fact", list(&missing)));
    }
    ensure(conn, &p.person_id, p.audience).await?;
    sqlx::query("INSERT OR IGNORE INTO memory_dream_profiles(run,person,audience,version,signature,prompt_before_version,cites)
        SELECT ?1,person,audience,version,signature,prompt_before_version,(SELECT json_group_array(json_array(c.fact,c.wording)) FROM memory_profile_cites c
          WHERE c.person=p.person AND c.audience=p.audience AND c.version=p.version) FROM memory_profiles p WHERE person=?2 AND audience=?3")
        .bind(run).bind(&p.person_id).bind(p.audience.as_str()).execute(&mut *conn).await?;
    commit(
        conn,
        &p.person_id,
        p.audience,
        version,
        &content,
        Write {
            source: "dream",
            reason: &reason,
            run: Some(run),
            signature: complete.then_some(sig.as_str()),
            attempted: true,
            lock: None,
        },
    )
    .await
}
/// Take back what a run that failed had written, so that the next one publishes nothing of it. A profile somebody wrote
/// to since is theirs and stays; one they only locked since stays locked, with the text it had. The attempt stays recorded: the next run asks about others first.
pub(super) async fn withdraw(conn: &mut SqliteConnection, run: &str) -> Result<()> {
    /// Person, audience, version, signature, the version prompts showed, and what the version cited.
    type Found = (String, String, i64, Option<String>, Option<i64>, String);
    let rows: Vec<Found> = sqlx::query_as(
        "SELECT person,audience,version,signature,prompt_before_version,cites FROM memory_dream_profiles d WHERE run=?1
         AND NOT EXISTS(SELECT 1 FROM memory_profile_versions v WHERE v.person=d.person AND v.audience=d.audience AND v.version>d.version AND v.run IS NOT ?1)
         ORDER BY person,audience",
    )
    .bind(run)
    .fetch_all(&mut *conn)
    .await?;
    for (person, audience, version, signature, before, cites) in rows {
        for table in ["memory_profile_cites", "memory_profile_versions"] {
            sqlx::query(&format!(
                "DELETE FROM {table} WHERE person=? AND audience=? AND version>?"
            ))
            .bind(&person)
            .bind(&audience)
            .bind(version)
            .execute(&mut *conn)
            .await?;
        }
        sqlx::query("INSERT OR REPLACE INTO memory_profile_cites(person,audience,version,fact,wording)
            SELECT ?1,?2,?3,json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?4)")
            .bind(&person).bind(&audience).bind(version).bind(cites).execute(&mut *conn).await?;
        // The hold on what prompts show was put there by the run too, unless an earlier edit still waits.
        sqlx::query("UPDATE memory_profiles SET version=?1,signature=?2,prompt_before_version=?3,updated_at=?4 WHERE person=?5 AND audience=?6")
            .bind(version).bind(signature).bind(before).bind(layers::now()).bind(&person).bind(&audience).execute(&mut *conn).await?;
    }
    Ok(())
}
fn list(ids: &BTreeSet<i64>) -> String {
    ids.iter().map(i64::to_string).collect::<Vec<_>>().join(",")
}

/// Finish, for a run that did not fail, after its proposals: each group's list from the window (an owner's
/// pinned list and a group without messages keep theirs), then the program cleanup of every current profile.
pub(super) async fn finish(conn: &mut SqliteConnection, run: &str) -> Result<Value> {
    let w = window(conn, run).await?;
    let (ranked, _) = ranking(conn, &w).await?;
    let pins = pinned(conn).await?;
    let (mut written, mut kept) = (vec![], vec![]);
    let at = layers::now();
    for (space, roots) in ranked {
        if pins.contains(&space) {
            kept.push(space);
            continue;
        }
        sqlx::query("DELETE FROM memory_space_members WHERE space=?")
            .bind(&space)
            .execute(&mut *conn)
            .await?;
        for (i, root) in roots.iter().enumerate() {
            sqlx::query("INSERT INTO memory_space_members(space,position,person,source,run,updated_at) VALUES(?,?,?,'dream',?,?)")
                .bind(&space).bind(i as i64 + 1).bind(root).bind(run).bind(&at).execute(&mut *conn).await?;
        }
        written.push(space);
    }
    let cleaned = cleanup(conn, run).await?;
    sqlx::query("UPDATE memory_profiles SET prompt_before_version=NULL WHERE prompt_before_version IS NOT NULL")
        .execute(&mut *conn).await?;
    sqlx::query("DELETE FROM memory_prompt_members")
        .execute(&mut *conn)
        .await?;
    Ok(json!({"members":{"written":written,"pinned":kept},"cleaned":cleaned}))
}
/// A program version for each current root's profile with a failing or superseded ID, locked ones too; the
/// signature stays, so a changed available set is still due. A disabled person's profile waits.
async fn cleanup(conn: &mut SqliteConnection, run: &str) -> Result<Vec<Value>> {
    let rows: Vec<(String, String, i64)> = sqlx::query_as("SELECT p.person,p.audience,p.version FROM memory_profiles p JOIN persons x ON x.id=p.person
        WHERE p.version>0 AND x.current_root IS NULL AND x.enabled AND NOT EXISTS(SELECT 1 FROM forgotten_people f WHERE f.person=x.id)
        ORDER BY p.person,p.audience")
        .fetch_all(&mut *conn).await?;
    // Validate each current revision independently. A malformed historical
    // row must not block other people's publications or a privacy erasure.
    let mut out = vec![];
    let mut valid = Vec::new();
    for (person, aud, version) in rows {
        let aud = Audience::parse(&aud)?;
        match content_at(conn, &person, aud, version).await {
            Ok(Some(c)) => valid.push((person, aud, version, c)),
            Ok(None) => continue,
            Err(e) if code(e.as_ref()) == Some("profile_snapshot_invalid") => {
                out.push(
                    json!({"person_id":person,"audience":aud,"code":"profile_snapshot_invalid"}),
                );
            }
            Err(e) => return Err(e),
        }
    }
    let cited = Cited::load(conn, valid.iter().flat_map(|(_, _, _, c)| c.chain_ids())).await?;
    for (person, aud, version, c) in valid {
        let (kept, failed, replaced) = cited.content(&c, &person, aud);
        if failed.is_empty() && replaced.is_empty() {
            continue;
        }
        let mut parts = vec![];
        if !failed.is_empty() {
            parts.push(format!("程序删除：依据失效 fact {}", list(&failed)));
        }
        if !replaced.is_empty() {
            parts.push(format!(
                "编号换成后继 {}",
                replaced
                    .iter()
                    .map(|(a, b)| format!("{a}->{b}"))
                    .collect::<Vec<_>>()
                    .join(",")
            ));
        }
        let reason = parts.join("；");
        let (version, _) = commit(
            conn,
            &person,
            aud,
            version,
            &kept,
            Write {
                source: "program",
                reason: &reason,
                run: Some(run),
                signature: None,
                attempted: false,
                lock: None,
            },
        )
        .await?;
        out.push(json!({"person_id":person,"audience":aud,"version":version,"dropped":failed}));
    }
    Ok(out)
}

// ------------------------------------------------------------------ the owner's control methods

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Show {
    person_id: String,
    audience: Audience,
    #[serde(default)]
    content: bool,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Diff {
    person_id: String,
    audience: Audience,
    from: i64,
    to: i64,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Members {
    space: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)] // request_id is the receipt's, read by the control domain
struct Apply {
    request_id: String,
    person_id: String,
    audience: Audience,
    expected_version: i64,
    /// The available-fact signature the owner read with the version: the write is refused once it changed.
    signature: String,
    entries: Vec<Entry>,
    topics: Vec<Topic>,
    reason: String,
    /// A generated plan the owner left as it was: the write keeps the profile's lock state.
    #[serde(default)]
    keep_lock: bool,
    /// The plan was generated without comparing every available fact: the write records no signature, so
    /// the profile stays due.
    #[serde(default)]
    incomplete: bool,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
struct Rollback {
    request_id: String,
    person_id: String,
    audience: Audience,
    expected_version: i64,
    version: i64,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
struct Lock {
    request_id: String,
    person_id: String,
    audience: Audience,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
struct Pin {
    request_id: String,
    space: String,
    persons: Vec<String>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(dead_code)]
struct Unpin {
    request_id: String,
    space: String,
}

/// The capability each profile method needs; content additionally needs control.memory.content.read.
pub(crate) fn capability(method: &str) -> Option<&'static str> {
    match method {
        "memory.profile.show" | "memory.profile.history" | "memory.profile.members" => {
            Some("control.memory.metadata.read")
        }
        "memory.profile.diff" => Some("control.memory.content.read"),
        "memory.profile.apply"
        | "memory.profile.rollback"
        | "memory.profile.lock"
        | "memory.profile.unlock"
        | "memory.profile.pin"
        | "memory.profile.unpin" => Some("control.memory.mutate"),
        _ => None,
    }
}
/// Whose profile content a reader may see. The operator and a command read all of it; a model's tool call
/// reads only what its conversation shows: in a group the public profiles, in a private chat the
/// counterpart's own two.
pub(crate) enum Seen {
    All,
    Group,
    Counterpart(String),
}
impl Seen {
    /// What a plugin's invocation handle may read: a `tool.call` handle is the model's call, so it reads as
    /// that turn's conversation; a `command.invoke` handle is the person's command.
    pub(crate) async fn of_handle(conn: &mut SqliteConnection, handle: &str) -> Result<Self> {
        let (method, exec): (String, String) =
            sqlx::query_as("SELECT method,execution FROM host_calls WHERE handle=?")
                .bind(handle)
                .fetch_one(&mut *conn)
                .await?;
        if method != "tool.call" {
            return Ok(Seen::All);
        }
        let mut home: Option<String> = sqlx::query_scalar("WITH RECURSIVE lineage(id) AS(SELECT ? UNION SELECT o.parent FROM lineage l JOIN executions x ON x.id=l.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL)
            SELECT e.entry_id FROM lineage l JOIN executions x ON x.id=l.id JOIN events e ON e.id=x.source LIMIT 1")
            .bind(&exec).fetch_optional(&mut *conn).await?;
        if home.is_none() {
            home = crate::history::query::self_home(conn, &exec).await?;
        }
        let Some(home) = home else {
            return Ok(Seen::Group);
        };
        let (scope, root): (String, Option<String>) = sqlx::query_as("SELECT n.scope,coalesce(p.current_root,p.id) FROM entries n
            LEFT JOIN assignments s ON s.id=n.actor_stage LEFT JOIN persons p ON p.id=s.original_person WHERE n.id=?")
            .bind(&home).fetch_one(&mut *conn).await?;
        Ok(match (scope.as_str(), root) {
            ("private", Some(root)) => Seen::Counterpart(root),
            _ => Seen::Group,
        })
    }
    fn content(&self, person: &str, aud: Audience) -> Result<()> {
        let shown = match self {
            Seen::All => true,
            Seen::Group => aud == Audience::Public,
            Seen::Counterpart(root) => person == root,
        };
        if shown {
            Ok(())
        } else {
            Err("forbidden".into())
        }
    }
}
pub(crate) fn reads_content(method: &str, args: &Value) -> bool {
    matches!(method, "memory.profile.show" | "memory.profile.history") && args["content"] == true
}
fn body<T: serde::de::DeserializeOwned>(value: &Value) -> Result<T> {
    serde_json::from_value(value.clone()).map_err(|_| "invalid_command_body".into())
}
/// A write body's shape, checked before the control domain admits its request ID.
pub(crate) fn dto(method: &str, value: &Value) -> Result<()> {
    match method {
        "memory.profile.apply" => body::<Apply>(value).map(drop),
        "memory.profile.rollback" => body::<Rollback>(value).map(drop),
        "memory.profile.lock" | "memory.profile.unlock" => body::<Lock>(value).map(drop),
        "memory.profile.pin" => body::<Pin>(value).map(drop),
        "memory.profile.unpin" => body::<Unpin>(value).map(drop),
        _ => Ok(()),
    }
}

pub(crate) async fn read(
    conn: &mut SqliteConnection,
    method: &str,
    args: &Value,
    seen: &Seen,
) -> Result<Value> {
    match method {
        "memory.profile.show" => {
            let a: Show = serde_json::from_value(args.clone()).map_err(|_| "validation_error")?;
            let owner = Owner::of(conn, &a.person_id).await?;
            if a.content {
                seen.content(&a.person_id, a.audience)?;
            }
            let row = profile(conn, &a.person_id, a.audience).await?;
            let version = row.as_ref().map_or(0, |r| r.version);
            let available = if owner.root == owner.id && !owner.forgotten {
                let facts = available(conn, &BTreeSet::from([owner.id.clone()]))
                    .await?
                    .remove(&(owner.id.clone(), a.audience))
                    .unwrap_or_default();
                json!({"facts":facts.len(),"signature":signed(&facts)})
            } else {
                Value::Null
            };
            let mut out = json!({"person_id":a.person_id,"audience":a.audience,
                "merged_into":(owner.root != owner.id).then_some(&owner.root),"version":version,
                "locked":row.as_ref().is_some_and(|r| r.locked),"signature":row.as_ref().and_then(|r| r.signature.clone()),
                "attempted_at":row.as_ref().and_then(|r| r.attempted_at.clone()),"available":available});
            if a.content {
                let c = content_at(conn, &a.person_id, a.audience, version)
                    .await?
                    .unwrap_or_default();
                out["entries"] = json!(c.entries);
                out["topics"] = json!(c.topics);
            }
            Ok(out)
        }
        "memory.profile.history" => {
            let a: Show = serde_json::from_value(args.clone()).map_err(|_| "validation_error")?;
            Owner::of(conn, &a.person_id).await?;
            if a.content {
                seen.content(&a.person_id, a.audience)?;
            }
            let mut versions = vec![];
            for r in sqlx::query("SELECT version,entries,topics,source,reason,run,created_at FROM memory_profile_versions
                WHERE person=? AND audience=? ORDER BY version").bind(&a.person_id).bind(a.audience.as_str()).fetch_all(&mut *conn).await?
            {
                let c = decode(r.try_get("entries")?, r.try_get("topics")?)?;
                let mut v = json!({"version":r.try_get::<i64,_>("version")?,"source":r.try_get::<String,_>("source")?,
                    "run":r.try_get::<Option<String>,_>("run")?,"created_at":r.try_get::<String,_>("created_at")?,
                    "entries":c.entries.len(),"topics":c.topics.len()});
                if a.content {
                    v["reason"] = json!(r.try_get::<String, _>("reason")?);
                }
                versions.push(v);
            }
            Ok(json!({"person_id":a.person_id,"audience":a.audience,"versions":versions}))
        }
        "memory.profile.diff" => {
            let a: Diff = serde_json::from_value(args.clone()).map_err(|_| "validation_error")?;
            Owner::of(conn, &a.person_id).await?;
            seen.content(&a.person_id, a.audience)?;
            let old = content_at(conn, &a.person_id, a.audience, a.from)
                .await?
                .ok_or_else(|| refused("unknown_version", a.from))?;
            let new = content_at(conn, &a.person_id, a.audience, a.to)
                .await?
                .ok_or_else(|| refused("unknown_version", a.to))?;
            Ok(diff(a.from, a.to, &old, &new))
        }
        "memory.profile.members" => {
            let a: Members =
                serde_json::from_value(args.clone()).map_err(|_| "validation_error")?;
            let rows: Vec<(String, String, Option<String>, String)> = sqlx::query_as(
                "SELECT person,source,run,updated_at FROM memory_space_members WHERE space=? ORDER BY position",
            )
            .bind(&a.space)
            .fetch_all(&mut *conn)
            .await?;
            let first = rows.first();
            Ok(
                json!({"space":a.space,"members":rows.iter().map(|r| &r.0).collect::<Vec<_>>(),
                "source":first.map(|r| &r.1),"run":first.and_then(|r| r.2.as_ref()),"updated_at":first.map(|r| &r.3)}),
            )
        }
        _ => Err("unsupported_control_method".into()),
    }
}

/// Equal entries are unchanged; an unmatched new entry sharing a fact with an unmatched old one rewrote it; the
/// rest were added or removed (upstream diff_entries). Topics compare by name.
fn diff(from: i64, to: i64, old: &Content, new: &Content) -> Value {
    let mut remaining = old.entries.clone();
    let (mut kept, mut unmatched) = (vec![], vec![]);
    for e in &new.entries {
        if let Some(i) = remaining.iter().position(|o| o == e) {
            kept.push(remaining.remove(i));
        } else {
            unmatched.push(e.clone());
        }
    }
    let (mut rewritten, mut added) = (vec![], vec![]);
    for e in unmatched {
        if let Some(i) = remaining
            .iter()
            .position(|o| o.fact_ids.iter().any(|n| e.fact_ids.contains(n)))
        {
            rewritten.push(json!([remaining.remove(i), e]));
        } else {
            added.push(e);
        }
    }
    let order: Vec<&Entry> = old.entries.iter().filter(|o| kept.contains(o)).collect();
    let reordered = order.iter().zip(&kept).any(|(a, b)| *a != b);
    let names = |c: &Content| {
        c.topics
            .iter()
            .map(|t| t.text.clone())
            .collect::<HashSet<_>>()
    };
    let (before, after) = (names(old), names(new));
    json!({"from":from,"to":to,"added":added,"removed":remaining,"rewritten":rewritten,"unchanged":kept.len(),
        "reordered":reordered,
        "topics":{"added":new.topics.iter().filter(|t| !before.contains(&t.text)).collect::<Vec<_>>(),
                  "removed":old.topics.iter().filter(|t| !after.contains(&t.text)).collect::<Vec<_>>()}})
}

/// The owner's writes. Each returns metadata only: the control receipt keeps the result, and no erasure
/// reaches a receipt's text.
pub(crate) async fn write(
    conn: &mut SqliteConnection,
    method: &str,
    value: &Value,
) -> Result<Value> {
    match method {
        "memory.profile.apply" => {
            let a: Apply = body(value)?;
            Owner::of(conn, &a.person_id).await?.writable()?;
            let content = validate(&a.entries, &a.topics, &a.reason)?;
            let root = a.person_id.clone();
            let cited = Cited::load(conn, content.ids()).await?;
            let (checked, failed, _) = cited.content(&content, &root, a.audience);
            if !failed.is_empty() {
                return Err(refused("unavailable_fact", list(&failed)));
            }
            let facts = available(conn, &BTreeSet::from([root.clone()]))
                .await?
                .remove(&(root.clone(), a.audience))
                .unwrap_or_default();
            if signed(&facts) != a.signature {
                return Err(refused("signature_changed", ""));
            }
            let (version, written) = commit(
                conn,
                &root,
                a.audience,
                a.expected_version,
                &checked,
                Write {
                    source: "owner",
                    reason: &a.reason,
                    run: None,
                    signature: (!a.incomplete).then_some(a.signature.as_str()),
                    attempted: false,
                    lock: (!a.keep_lock).then_some(true),
                },
            )
            .await?;
            let locked = ensure(conn, &root, a.audience).await?.locked;
            Ok(
                json!({"person_id":root,"audience":a.audience,"version":version,"written":written,"locked":locked}),
            )
        }
        "memory.profile.rollback" => {
            let a: Rollback = body(value)?;
            Owner::of(conn, &a.person_id).await?.writable()?;
            let target = content_at(conn, &a.person_id, a.audience, a.version)
                .await?
                .ok_or_else(|| refused("unknown_version", a.version))?;
            // A version written before a fact failed, or before its text was corrected, comes back without it: the check
            // runs again.
            let old = stale(conn, &a.person_id, a.audience, a.version).await?;
            let (target, lost) = target.split(|n| !old.contains(&n));
            let cited = Cited::load(conn, target.chain_ids()).await?;
            let (checked, mut failed, _) = cited.content(&target, &a.person_id, a.audience);
            failed.extend(lost.ids().filter(|n| old.contains(n)));
            let reason = format!("owner rollback to v{}", a.version);
            let (version, written) = commit(
                conn,
                &a.person_id,
                a.audience,
                a.expected_version,
                &checked,
                Write {
                    source: "owner",
                    reason: &reason,
                    run: None,
                    signature: None,
                    attempted: false,
                    lock: Some(true),
                },
            )
            .await?;
            Ok(
                json!({"person_id":a.person_id,"audience":a.audience,"version":version,"written":written,"locked":true,
                "dropped":failed}),
            )
        }
        "memory.profile.lock" | "memory.profile.unlock" => {
            let a: Lock = body(value)?;
            Owner::of(conn, &a.person_id).await?.writable()?;
            let row = ensure(conn, &a.person_id, a.audience).await?;
            let locked = method == "memory.profile.lock";
            sqlx::query(
                "UPDATE memory_profiles SET locked=?,updated_at=? WHERE person=? AND audience=?",
            )
            .bind(locked)
            .bind(layers::now())
            .bind(&a.person_id)
            .bind(a.audience.as_str())
            .execute(&mut *conn)
            .await?;
            Ok(
                json!({"person_id":a.person_id,"audience":a.audience,"version":row.version,"locked":locked}),
            )
        }
        "memory.profile.pin" => {
            let a: Pin = body(value)?;
            known_space(conn, &a.space).await?;
            // The whole list is checked before the old one goes: one to five persons, each taken as its
            // current root (upstream pin_members), no root twice, each having spoken in that group.
            if a.persons.is_empty() {
                return Err(refused("no_members", ""));
            }
            if a.persons.len() > MAX_MEMBERS {
                return Err(refused("too_many_members", a.persons.len()));
            }
            let mut roots = vec![];
            for p in &a.persons {
                let owner = Owner::of(conn, p).await?;
                if owner.forgotten {
                    return Err(refused("unknown_person", p));
                }
                roots.push(owner.root);
            }
            if roots.iter().collect::<HashSet<_>>().len() != roots.len() {
                return Err(refused("duplicate_member", ""));
            }
            for p in &roots {
                let active: bool = sqlx::query_scalar(
                    "SELECT EXISTS(SELECT 1 FROM memory_group_relations WHERE person=? AND space=?)",
                )
                .bind(p)
                .bind(&a.space)
                .fetch_one(&mut *conn)
                .await?;
                if !active {
                    return Err(refused("inactive_member", p));
                }
            }
            sqlx::query(
                "INSERT OR IGNORE INTO memory_prompt_members(space,person_ids)
                SELECT ?1,json_group_array(person) FROM (
                    SELECT person FROM memory_space_members WHERE space=?1 ORDER BY position)",
            )
            .bind(&a.space)
            .execute(&mut *conn)
            .await?;
            sqlx::query("DELETE FROM memory_space_members WHERE space=?")
                .bind(&a.space)
                .execute(&mut *conn)
                .await?;
            let at = layers::now();
            for (i, p) in roots.iter().enumerate() {
                sqlx::query("INSERT INTO memory_space_members(space,position,person,source,run,updated_at) VALUES(?,?,?,'owner',NULL,?)")
                    .bind(&a.space).bind(i as i64 + 1).bind(p).bind(&at).execute(&mut *conn).await?;
            }
            Ok(json!({"space":a.space,"members":roots,"source":"owner"}))
        }
        "memory.profile.unpin" => {
            let a: Unpin = body(value)?;
            known_space(conn, &a.space).await?;
            sqlx::query(
                "UPDATE memory_space_members SET source='dream',updated_at=? WHERE space=?",
            )
            .bind(layers::now())
            .bind(&a.space)
            .execute(&mut *conn)
            .await?;
            let members: Vec<String> = sqlx::query_scalar(
                "SELECT person FROM memory_space_members WHERE space=? ORDER BY position",
            )
            .bind(&a.space)
            .fetch_all(&mut *conn)
            .await?;
            Ok(json!({"space":a.space,"members":members,"source":"dream"}))
        }
        _ => Err("unsupported_control_method".into()),
    }
}
async fn known_space(conn: &mut SqliteConnection, space: &str) -> Result<()> {
    if !sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT 1 FROM entries WHERE scope='group' AND space=?)",
    )
    .bind(space)
    .fetch_one(conn)
    .await?
    {
        return Err(refused("unknown_space", space));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn e(section: Option<&str>, text: &str, ids: &[i64]) -> Entry {
        Entry {
            section: section.map(Into::into),
            text: text.into(),
            fact_ids: ids.to_vec(),
            predecessors: vec![],
        }
    }
    fn t(text: &str, ids: &[i64]) -> Topic {
        Topic {
            text: text.into(),
            fact_ids: ids.to_vec(),
            predecessors: vec![],
        }
    }
    fn rule(entries: &[Entry], topics: &[Topic], reason: &str) -> Option<&'static str> {
        validate(entries, topics, reason)
            .err()
            .and_then(|e| code(e.as_ref()))
    }

    #[test]
    fn structural_rules_name_their_code() {
        let ok = e(Some("身份"), "读书会  借书", &[1]);
        let folded = validate(std::slice::from_ref(&ok), &[], "r").unwrap();
        assert_eq!(folded.entries[0].text, "读书会 借书");
        assert_eq!(rule(&[e(None, "  ", &[1])], &[], "r"), Some("empty_text"));
        let formatted = validate(&[e(Some(" 指导 "), "第一行\n第二行", &[1])], &[], "r").unwrap();
        assert_eq!(formatted.entries[0].section.as_deref(), Some("指导"));
        assert_eq!(formatted.entries[0].text, "第一行 第二行");
        assert_eq!(rule(&[e(None, "a", &[])], &[], "r"), Some("empty_facts"));
        assert_eq!(
            rule(&[e(None, "a", &[1, 1])], &[], "r"),
            Some("duplicate_facts")
        );
        assert_eq!(rule(&[], &[t("一二三四五六七八九", &[1])], "r"), None);
        assert_eq!(
            rule(&[], &[t("a", &[1]), t("a", &[2])], "r"),
            Some("duplicate_topic")
        );
        assert_eq!(rule(&[ok], &[], " "), Some("empty_reason"));
    }

    #[test]
    fn a_refusal_is_kept_as_its_code() {
        assert_eq!(
            receipt_error(refused("version_changed", 3)).to_string(),
            "version_conflict"
        );
        assert_eq!(
            receipt_error(refused("unavailable_fact", "1,2")).to_string(),
            "unavailable_fact"
        );
        assert!(refusal("unavailable_fact") && !refusal("version_changed"));
    }

    #[test]
    fn a_malformed_snapshot_is_refused_by_its_code_alone() {
        let refused = decode(r#"["fixture"]"#, "[]").unwrap_err();
        assert_eq!(refused.to_string(), "profile_snapshot_invalid");
        assert_eq!(failure(refused.as_ref()), "profile_snapshot_invalid");
    }

    #[test]
    fn signature_is_order_free() {
        assert_eq!(signature(&[3, 1, 2]), signature(&[1, 2, 3]));
        assert_eq!(signature(&[7]), format!("{:x}", Sha256::digest("7")));
    }

    #[test]
    fn a_corrected_text_changes_the_signature() {
        assert_eq!(signed(&[(2, 1), (1, 1)]), signature(&[1, 2]));
        assert_eq!(
            signed(&[(2, 3), (1, 1)]),
            format!("{:x}", Sha256::digest("1,2:3"))
        );
    }

    #[test]
    fn diff_matches_rewrites_by_shared_fact() {
        let old = Content {
            entries: vec![e(None, "a", &[1]), e(None, "b", &[2]), e(None, "c", &[3])],
            topics: vec![t("x", &[1]), t("y", &[2])],
        };
        let new = Content {
            entries: vec![e(None, "a", &[1]), e(None, "b2", &[2]), e(None, "d", &[4])],
            topics: vec![t("x", &[1])],
        };
        let d = diff(1, 2, &old, &new);
        assert_eq!(d["unchanged"], 1);
        assert_eq!(d["rewritten"][0][1]["text"], "b2");
        assert_eq!(d["added"][0]["text"], "d");
        assert_eq!(d["removed"][0]["text"], "c");
        assert_eq!(d["topics"]["removed"][0]["text"], "y");
    }

    #[test]
    fn a_rendered_entry_shows_two_ids() {
        assert_eq!(
            line(&e(Some("兴趣"), "爬山", &[3, 4, 5])),
            "- [兴趣] 爬山（fact:3,4）"
        );
        assert_eq!(
            topics_line(&[t("读书会", &[1]), t("爬山", &[2])]),
            "- 可查话题：读书会、爬山"
        );
    }
}
