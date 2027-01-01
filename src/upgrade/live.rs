//! What Python Yuki knew, taken into the Host's own new store: people and their accounts, groups, chats,
//! memories, skills and schedules. Everything happens in one transaction, once, with the settled copy
//! of the Python database open read-only beside it. The store is empty before, so every number stays.
//!
//! What may come at all is decided in one place for each kind of row, and everything else follows
//! from that: `Import::admit` for messages, `Import::sources` for whatever was made from messages.
mod chats;
mod memories;
mod notices;
mod people;
mod recalls;
mod schedules;
mod skills;
mod tables;

pub(crate) use chats::room;
pub(crate) use recalls::taken_back;
pub(super) use schedules::overdue;

use crate::{Result, history::normalize::fold};
use chrono::{DateTime, NaiveDateTime, SecondsFormat, Utc};
use futures_util::TryStreamExt;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Connection, SqliteConnection, sqlite::SqliteConnectOptions};
use std::{
    collections::{BTreeMap, BTreeSet, HashMap, HashSet},
    path::Path,
};

/// Without these there is no telling who said what where, so nothing can be carried.
const REQUIRED: [(&str, &str); 9] = [
    (
        "persons",
        "id display_name merged_into_person_id is_superuser enabled",
    ),
    ("accounts", "id platform external_account_id display_name"),
    (
        "account_assignments",
        "id account_id kind person_id status started_at ended_at first_seen_at",
    ),
    ("spaces", "id name enabled"),
    (
        "space_bindings",
        "id space_id platform external_space_id status",
    ),
    (
        "canonical_conversations",
        "id kind person_id identity_binding_id space_id entry_presence_id generation starts_after_event_id",
    ),
    (
        "chat_events",
        "id canonical_event_id canonical_conversation_id author_kind author_person_id direction content segments_json occurred_at observed_at",
    ),
    (
        "memory_facts",
        "id scope_type kind memory_key content status conflict_state supersedes_id canonical_subject_person_id",
    ),
    (
        "memory_evidence",
        "id fact_id event_id relation excerpt authority",
    ),
];
/// Rows of these name each other in ways the import follows, so a broken reference stops it.
const FOLLOWED: [&str; 16] = [
    "persons",
    "accounts",
    "account_assignments",
    "spaces",
    "space_bindings",
    "memberships",
    "canonical_conversations",
    "chat_events",
    "memory_facts",
    "memory_evidence",
    "memory_profiles",
    "memory_profile_versions",
    "automations",
    "automation_versions",
    "skills",
    "skill_versions",
];
/// How many left-out rows of one kind the report names; the counts are always whole.
const NAMED: usize = 20;

/// One source row, by column.
pub(super) struct Row(Map<String, Value>);
impl Row {
    fn text(&self, name: &str) -> Option<&str> {
        self.0.get(name)?.as_str().filter(|text| !text.is_empty())
    }
    fn string(&self, name: &str) -> String {
        self.text(name).unwrap_or_default().to_owned()
    }
    fn number(&self, name: &str) -> Option<i64> {
        self.0.get(name)?.as_i64()
    }
    fn is(&self, name: &str) -> bool {
        self.number(name).is_some_and(|value| value != 0)
    }
    fn time(&self, name: &str) -> Option<i64> {
        milliseconds(self.text(name)?)
    }
    /// A moment kept as seconds, not as a date.
    fn moment(&self, name: &str) -> Option<i64> {
        self.0
            .get(name)?
            .as_f64()
            .map(|seconds| (seconds * 1000.0) as i64)
    }
    /// The row's own integer or text key.
    fn key(&self, name: &str) -> String {
        match self.0.get(name) {
            Some(Value::String(key)) => key.clone(),
            Some(Value::Null) | None => String::new(),
            Some(key) => key.to_string(),
        }
    }
    fn json(&self, name: &str) -> Option<Value> {
        serde_json::from_str(self.text(name)?).ok()
    }
}

/// SQLAlchemy keeps UTC without saying so.
pub(crate) fn milliseconds(raw: &str) -> Option<i64> {
    if let Ok(time) = DateTime::parse_from_rfc3339(&raw.replacen(' ', "T", 1)) {
        return Some(time.timestamp_millis());
    }
    ["%Y-%m-%d %H:%M:%S%.f", "%Y-%m-%dT%H:%M:%S%.f"]
        .iter()
        .find_map(|form| NaiveDateTime::parse_from_str(raw, form).ok())
        .map(|time| time.and_utc().timestamp_millis())
}
fn stamp(milliseconds: i64) -> Option<String> {
    DateTime::<Utc>::from_timestamp_millis(milliseconds)
        .map(|time| time.to_rfc3339_opts(SecondsFormat::Millis, true))
}
pub(crate) fn now() -> i64 {
    DateTime::<Utc>::from(std::time::SystemTime::now()).timestamp_millis()
}

#[derive(Default)]
struct Count {
    rows: BTreeMap<&'static str, i64>,
    named: BTreeMap<&'static str, Vec<String>>,
}

/// A private or group conversation as this store has it.
struct Place {
    entry: String,
    group: Option<String>,
    topic: Option<String>,
    /// The other's account in a private conversation, the Bot's, and whose conversation it is.
    actor: Option<String>,
    bot: Option<String>,
    person: Option<String>,
    generation: i64,
    /// Messages up to here belong to an earlier window; the last of them that came along.
    floor: i64,
    before: Option<i64>,
    /// The ended execution that has read its messages.
    heard: Option<String>,
}
/// One period in which an account belonged to somebody, or to Yuki.
#[derive(Clone)]
struct Stage {
    id: String,
    account: String,
    person: Option<String>,
    platform: String,
    begun: i64,
    ended: Option<i64>,
}
/// A message that was admitted. There is one for every message, so it holds no text.
#[derive(Clone, Copy)]
struct Said {
    place: u32,
    /// Who said it; none for Yuki.
    person: Option<u32>,
    /// The message that made Yuki say it, and the one she answered, as they are here.
    cause: Option<i64>,
    answered: Option<i64>,
}
/// What people went by in the messages they were taken out of, as it was written there.
type Names = BTreeSet<String>;
struct Fact {
    id: String,
    /// Who was taken out of the messages it was made from.
    names: Names,
    /// False when it was withdrawn: then nothing that repeats it may come either.
    words: bool,
}

struct Import {
    source: SqliteConnection,
    columns: BTreeMap<String, BTreeSet<String>>,
    counts: BTreeMap<&'static str, Count>,
    /// What only an operator can decide, by internal id.
    refused: Vec<String>,
    /// The operator accepted that what cannot be placed stays behind.
    accepted: bool,
    zone: String,
    people: Vec<String>,
    person: HashMap<String, u32>,
    /// Each person's one root, which can be the person.
    roots: HashMap<String, String>,
    stages: HashMap<String, Stage>,
    numbers: HashMap<(String, String), Vec<String>>,
    periods: HashMap<String, Vec<String>>,
    /// The number of each account.
    natives: HashMap<String, String>,
    groups: HashMap<String, String>,
    /// The addresses of each space.
    spaces: HashMap<String, Vec<String>>,
    places: Vec<Place>,
    conversations: HashMap<String, u32>,
    said: HashMap<i64, Said>,
    /// Messages Yuki took back.
    barred: HashSet<i64>,
    /// The numbers of messages that stayed behind, by conversation.
    barred_numbers: HashSet<(u32, String)>,
    /// Messages somebody was taken out of, here or before.
    cut: HashSet<i64>,
    /// The names that were still in them, and in what they answer. Whatever was written from a message carries
    /// them, and `may_stay` decides about it.
    withheld: HashMap<i64, Names>,
    /// Numbers of accounts that belong to nobody any more.
    abandoned: HashSet<(String, String)>,
    facts: HashMap<i64, Fact>,
    /// What Yuki was called, and so what a quotation of her own mention says.
    character: Option<String>,
}

/// Whether rows of a table are followed from one to the next.
pub(super) fn reads(table: &str) -> bool {
    FOLLOWED.contains(&table)
}

/// Why the live import cannot read this database at all; empty when it can.
pub(super) async fn missing(copy: &Path) -> Result<Vec<String>> {
    let mut source = open(copy).await?;
    let columns = columns(&mut source).await;
    source.close().await?;
    let columns = columns?;
    let mut missing = Vec::new();
    for (table, names) in REQUIRED {
        let Some(present) = columns.get(table) else {
            missing.push(table.to_owned());
            continue;
        };
        missing.extend(
            names
                .split(' ')
                .filter(|name| !present.contains(*name))
                .map(|name| format!("{table}.{name}")),
        );
    }
    Ok(missing)
}

/// The columns of the tables that are taken over, and a digest of their rows. `columns` are those of an earlier
/// look: the previous image can have added some since. When something was last seen or worked on is not content.
pub(super) async fn taken(copy: &Path, earlier: Option<&Value>) -> Result<Value> {
    const PASSING: [&str; 6] = [
        "updated_at",
        "last_seen_at",
        "last_confirmed_at",
        "claimed_by",
        "claimed_at",
        "revision",
    ];
    let mut source = open(copy).await?;
    let read: Result<_> = async {
        let present = columns(&mut source).await?;
        let mut chosen = BTreeMap::<String, Vec<String>>::new();
        match earlier {
            Some(earlier) => chosen = serde_json::from_value(earlier.clone())?,
            None => {
                for (table, names) in &present {
                    if reads(table) {
                        let mut names: Vec<_> = names.iter().cloned().collect();
                        names.retain(|name| !PASSING.contains(&name.as_str()));
                        chosen.insert(table.clone(), names);
                    }
                }
            }
        }
        let mut digest = Sha256::new();
        for (table, names) in &chosen {
            digest.update(json!([table, names]).to_string());
            let whole = present
                .get(table)
                .is_some_and(|known| names.iter().all(|name| known.contains(name)));
            if !whole || names.is_empty() {
                continue;
            }
            let values = names
                .iter()
                .map(|name| format!("quote(\"{}\")", name.replace('"', "\"\"")))
                .collect::<Vec<_>>()
                .join("||','||");
            let statement = format!("SELECT {values} FROM \"{table}\" ORDER BY 1");
            let mut rows = sqlx::query_scalar::<_, String>(&statement).fetch(&mut source);
            while let Some(row) = rows.try_next().await? {
                digest.update(row);
                digest.update("\n");
            }
        }
        Ok(json!({"columns":chosen,"sha256":format!("{:x}", digest.finalize())}))
    }
    .await;
    source.close().await?;
    read
}

async fn open(copy: &Path) -> Result<SqliteConnection> {
    let options = SqliteConnectOptions::new()
        .filename(copy)
        .read_only(true)
        .busy_timeout(std::time::Duration::from_secs(5))
        .pragma("trusted_schema", "OFF")
        .pragma("query_only", "ON");
    Ok(SqliteConnection::connect_with(&options).await?)
}
async fn columns(source: &mut SqliteConnection) -> Result<BTreeMap<String, BTreeSet<String>>> {
    let mut found = BTreeMap::<String, BTreeSet<String>>::new();
    let rows: Vec<(String, String)> = sqlx::query_as(
        "SELECT t.name,c.name FROM sqlite_schema t JOIN pragma_table_info(t.name) c
         WHERE t.type='table' AND upper(t.sql) LIKE 'CREATE TABLE %'",
    )
    .fetch_all(source)
    .await?;
    for (table, column) in rows {
        found.entry(table).or_default().insert(column);
    }
    Ok(found)
}

/// Import into an open transaction of a new store, and mark the store with what was read.
pub(crate) async fn import(
    db: &mut SqliteConnection,
    copy: &Path,
    found: &super::Contents,
    mark: &super::Mark<'_>,
) -> Result<Value> {
    sqlx::query(
        "INSERT INTO upgrade_imports(operation,source_sha256,revision,last_event,at) VALUES(?,?,?,?,?)",
    )
    .bind(mark.operation)
    .bind(mark.source_sha256)
    .bind(&found.revision)
    .bind(found.last_event)
    .bind(now())
    .execute(&mut *db)
    .await?;
    let mut run = Import::new(open(copy).await?, mark.accepted);
    run.character.clone_from(&found.character);
    let result = async {
        run.columns = columns(&mut run.source).await?;
        if mark.carried {
            return run.all(db, found).await;
        }
        // Nothing came, but the numbers were given out all the same.
        run.numbers_given_out(db, found).await?;
        Ok(Value::Null)
    }
    .await;
    run.source.close().await?;
    result
}

impl Import {
    fn new(source: SqliteConnection, accepted: bool) -> Self {
        Self {
            source,
            columns: BTreeMap::new(),
            counts: BTreeMap::new(),
            refused: Vec::new(),
            accepted,
            zone: std::env::var("DEFAULT_TIMEZONE")
                .ok()
                .filter(|zone| zone.parse::<chrono_tz::Tz>().is_ok())
                .unwrap_or_else(|| "Asia/Shanghai".into()),
            people: Vec::new(),
            person: HashMap::new(),
            roots: HashMap::new(),
            stages: HashMap::new(),
            numbers: HashMap::new(),
            periods: HashMap::new(),
            natives: HashMap::new(),
            groups: HashMap::new(),
            spaces: HashMap::new(),
            places: Vec::new(),
            conversations: HashMap::new(),
            said: HashMap::new(),
            barred: HashSet::new(),
            barred_numbers: HashSet::new(),
            cut: HashSet::new(),
            withheld: HashMap::new(),
            abandoned: HashSet::new(),
            facts: HashMap::new(),
            character: None,
        }
    }

    async fn all(&mut self, db: &mut SqliteConnection, found: &super::Contents) -> Result<Value> {
        // A message that is only taken over must not be queued to have memories extracted from it.
        let extraction: Option<bool> =
            sqlx::query_scalar("SELECT enabled FROM extraction_policy WHERE id=1")
                .fetch_optional(&mut *db)
                .await?;
        sqlx::query("UPDATE extraction_policy SET enabled=0 WHERE id=1")
            .execute(&mut *db)
            .await?;
        self.people(db).await?;
        self.accounts(db).await?;
        self.groups(db).await?;
        self.members_of_groups(db).await?;
        self.places(db).await?;
        self.devices(db).await?;
        self.messages(db, found.last_event).await?;
        if !self.refused.is_empty() {
            return Err(crate::refused(self.refused.join("; ")));
        }
        self.memories(db).await?;
        let dreams = self.layers(db).await?;
        self.skills(db).await?;
        self.schedules(db).await?;
        self.notices(db).await?;
        self.numbers_given_out(db, found).await?;
        crate::privacy::scrub_imported(db).await?;
        // What the previous image read, reflected on or dreamt about is not paid for again.
        let reflections = self.reflections().await?;
        crate::memory::upkeep::taken_over(db, 0, &dreams, &reflections, crate::skills::now()?)
            .await?;
        if let Some(enabled) = extraction {
            sqlx::query("UPDATE extraction_policy SET enabled=? WHERE id=1")
                .bind(enabled)
                .execute(&mut *db)
                .await?;
        }
        self.report(found)
    }

    /// The hours of which the previous image began a scheduled reflection.
    async fn reflections(&mut self) -> Result<Vec<String>> {
        if !self.has("memory_self_reflection_cycles", "source_key") {
            return Ok(Vec::new());
        }
        Ok(sqlx::query_scalar(
            "SELECT source_key FROM memory_self_reflection_cycles WHERE \"trigger\"='scheduled' ORDER BY source_key",
        )
        .fetch_all(&mut self.source)
        .await?)
    }

    /// No number the previous image ever gave out is given to something else, whether its row came
    /// along, stayed behind or was deleted there: people and other rows still name it.
    async fn numbers_given_out(
        &mut self,
        db: &mut SqliteConnection,
        found: &super::Contents,
    ) -> Result<()> {
        // Upstream counts memories by the rows it has, so every column that names one counts too: a number,
        // a mark up to which something was read, or a list.
        let mut memory = found.marks.get("memory_facts").copied().unwrap_or(0);
        let mut statements = vec!["SELECT coalesce(max(id),0) FROM memory_facts".to_owned()];
        for (table, columns) in &self.columns {
            for column in columns {
                if (column == "fact_id" || column.ends_with("_fact_id"))
                    || (table == "memory_facts" && column == "supersedes_id")
                {
                    statements.push(format!(
                        "SELECT coalesce(max(CAST(\"{column}\" AS INTEGER)),0) FROM \"{table}\""
                    ));
                } else if table.starts_with("memory_") && column.ends_with("_json") {
                    // In a document it is a field that names one, or stands in a list of them, however deep.
                    let list = column.ends_with("fact_ids_json") || column == "prompt_before_json";
                    statements.push(format!(
                        "SELECT coalesce(max(j.value),0) FROM \"{table}\" t
                         JOIN json_tree(CASE WHEN json_valid(t.\"{column}\") THEN t.\"{column}\" ELSE '[]' END) j
                         WHERE j.type='integer' AND (j.key='fact_id' OR j.key GLOB '*_fact_id' OR rtrim(j.path,'\"') GLOB '*fact_ids'
                          OR j.path GLOB '*.window' OR ({list} AND j.path='$' AND typeof(j.key)='integer'))"
                    ));
                }
            }
        }
        if self.has("memory_facts", "id") {
            for statement in statements {
                let highest: i64 = sqlx::query_scalar(&statement)
                    .fetch_one(&mut self.source)
                    .await?;
                memory = memory.max(highest);
            }
        }
        let mark = |name: &str| found.marks.get(name).copied().unwrap_or(0);
        for (table, highest) in [
            ("events", found.last_event),
            ("memory_facts", memory),
            ("schedules", mark("automations")),
            ("skills", mark("skills")),
        ] {
            sqlx::query("INSERT INTO sqlite_sequence(name,seq) SELECT ?1,0 WHERE NOT EXISTS(SELECT 1 FROM sqlite_sequence WHERE name=?1)")
                .bind(table)
                .execute(&mut *db)
                .await?;
            sqlx::query("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name=?")
                .bind(highest)
                .bind(table)
                .execute(&mut *db)
                .await?;
        }
        Ok(())
    }

    fn intern(&mut self, person: &str) -> u32 {
        if let Some(known) = self.person.get(person) {
            return *known;
        }
        let index = u32::try_from(self.people.len()).unwrap_or(u32::MAX);
        self.people.push(person.to_owned());
        self.person.insert(person.to_owned(), index);
        index
    }
    /// Whether both are one person now.
    fn same(&self, one: &str, other: &str) -> bool {
        self.roots
            .get(one)
            .is_some_and(|root| self.roots.get(other) == Some(root))
    }
    fn place(&self, said: Said) -> &Place {
        &self.places[said.place as usize]
    }
    fn speaker(&self, said: Said) -> Option<&str> {
        Some(&self.people[said.person? as usize])
    }

    /// Whether what was made from these messages may come: each is here, and there is one. Whoever may
    /// not be named, was recalled or is not proven has no message here.
    fn sources(&self, events: &[i64]) -> bool {
        !events.is_empty() && events.iter().all(|event| self.said.contains_key(event))
    }

    /// Who was taken out of these messages.
    fn names(&self, events: &[i64]) -> Names {
        events
            .iter()
            .filter_map(|event| self.withheld.get(event))
            .flatten()
            .cloned()
            .collect()
    }

    fn has(&self, table: &str, column: &str) -> bool {
        self.columns
            .get(table)
            .is_some_and(|columns| columns.contains(column))
    }

    /// The statement that reads whole rows of a source table, for the columns this revision has.
    fn select(&self, table: &str, rest: &str) -> Option<String> {
        let columns = self.columns.get(table)?;
        let pairs = columns
            .iter()
            .map(|name| format!("'{name}',\"{name}\""))
            .collect::<Vec<_>>()
            .join(",");
        Some(format!(
            "SELECT json_object({pairs}) FROM \"{table}\" {rest}"
        ))
    }
    async fn rows(&mut self, table: &str, rest: &str) -> Result<Vec<Row>> {
        let Some(statement) = self.select(table, rest) else {
            return Ok(Vec::new());
        };
        let mut found = Vec::new();
        let mut rows = sqlx::query_scalar::<_, String>(&statement).fetch(&mut self.source);
        while let Some(raw) = rows.try_next().await? {
            found.push(Row(serde_json::from_str(&raw)?));
        }
        Ok(found)
    }

    fn count(&mut self, table: &'static str, what: &'static str) {
        *self
            .counts
            .entry(table)
            .or_default()
            .rows
            .entry(what)
            .or_default() += 1;
    }
    /// Count a row that stays behind, and name the first of them.
    fn leave(&mut self, table: &'static str, why: &'static str, key: impl ToString) {
        self.count(table, why);
        let named = self
            .counts
            .entry(table)
            .or_default()
            .named
            .entry(why)
            .or_default();
        if named.len() < NAMED {
            named.push(key.to_string());
        }
    }

    /// Every source table with rows: how many were taken over, and what became of the others.
    fn report(&self, found: &super::Contents) -> Result<Value> {
        let mut report = Map::new();
        for (table, rows) in &found.rows {
            let mut line = json!({"rows":rows});
            if let Some(count) = self.counts.get(table.as_str()) {
                line["taken_over"] = json!(count.rows);
                if !count.named.is_empty() {
                    line["first"] = json!(count.named);
                }
            } else {
                let (what, why) = tables::disposition(table);
                line["disposition"] = json!(what);
                line["reason"] = json!(why);
            }
            report.insert(table.clone(), line);
        }
        Ok(json!({"tables":report}))
    }

    /// A new execution that has already ended, for rows that must name what they came from. It holds no
    /// model request, budget or work, so nothing can continue it. It leaves with the messages it names.
    async fn execution(
        &mut self,
        db: &mut SqliteConnection,
        origin: &str,
        entry: &str,
        from: &[i64],
    ) -> Result<String> {
        sqlx::query("INSERT INTO main_origins(ref,kind,conversation) VALUES(?,'work',?)")
            .bind(origin)
            .bind(entry)
            .execute(&mut *db)
            .await?;
        let id = crate::identity::new_id(db).await?;
        sqlx::query("INSERT INTO executions(id,state,origin) VALUES(?,'completed',?)")
            .bind(&id)
            .bind(origin)
            .execute(&mut *db)
            .await?;
        untraced(db, &id).await?;
        for event in from {
            sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
                .bind(&id)
                .bind(event)
                .execute(&mut *db)
                .await?;
        }
        Ok(id)
    }
}

/// Whether words written from messages may stay: they name nobody who was taken out of one of them. This is
/// the one rule for every such text. A name inside a longer word or number is not one.
fn may_stay(names: &Names, words: &str) -> bool {
    let letter = |c: char| c.is_ascii_alphanumeric();
    let words = fold(words);
    names.iter().map(|name| fold(name)).all(|name| {
        name.is_empty()
            || !words.char_indices().any(|(at, _)| {
                words[at..].strip_prefix(name.as_str()).is_some_and(|rest| {
                    !(name.starts_with(letter) && words[..at].ends_with(letter)
                        || name.ends_with(letter) && rest.starts_with(letter))
                })
            })
    })
}
/// The same words with those names taken out, or None when one of them still stands.
fn without(names: &Names, words: &str) -> Option<String> {
    let words = crate::privacy::mentions::withheld(words, names);
    may_stay(names, &words).then_some(words)
}

/// The trace says when something ran here. What was taken over did not.
async fn untraced(db: &mut SqliteConnection, execution: &str) -> Result<()> {
    sqlx::query("DELETE FROM control_trace_entries WHERE execution=?")
        .bind(execution)
        .execute(db)
        .await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn words_stay_unless_they_name_somebody_who_was_taken_out() {
        let names = Names::from(["Al".to_owned(), "小林".to_owned()]);
        for (words, stays, left) in [
            ("also at the mall", true, Some("also at the mall")),
            ("ask Al, then go", false, Some("ask [已删除用户], then go")),
            ("和小林去看海", false, Some("和[已删除用户]去看海")),
            // Written in another case it is still the name, and cannot be taken out word by word.
            ("ask AL", false, None),
        ] {
            assert_eq!(may_stay(&names, words), stays, "{words}");
            assert_eq!(without(&names, words).as_deref(), left, "{words}");
        }
        assert!(may_stay(&Names::new(), "Al"));
    }
}
