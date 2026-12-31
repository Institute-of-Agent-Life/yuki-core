//! What Python Yuki knew, taken into the Host's own store: people and their accounts, groups, chats,
//! memories and schedules. Everything happens in one transaction of the store's writer, with the
//! settled copy of the Python database open read-only beside it.
//!
//! `upgrade_rows` remembers which source row became which row here. A later upgrade, after the
//! previous image ran again, adds what is new, follows what only that image changed, keeps what only
//! the Host changed, and stops with the name of whatever both did.
mod chats;
mod memories;
mod people;
mod schedules;
mod tables;

use crate::{Result, memory::scope::hash};
use chrono::{DateTime, NaiveDateTime, SecondsFormat, Utc};
use futures_util::TryStreamExt;
use serde_json::{Map, Value, json};
use sqlx::{Connection, Row as _, SqliteConnection, sqlite::SqliteConnectOptions};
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
fn milliseconds(raw: &str) -> Option<i64> {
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
fn now() -> i64 {
    DateTime::<Utc>::from(std::time::SystemTime::now()).timestamp_millis()
}

/// What to do with a source row, given what an earlier upgrade recorded for it.
enum Step {
    /// Nothing is known of it.
    Insert,
    /// Only the previous image changed it.
    Follow(String),
    /// Nobody changed it, or only the Host did.
    Keep(String),
    /// It was taken over and has been erased here since.
    Gone,
}
struct Known {
    target: String,
    given: Option<String>,
    held: Option<String>,
}

#[derive(Default)]
struct Count {
    rows: BTreeMap<&'static str, i64>,
    named: BTreeMap<&'static str, Vec<String>>,
}

/// A private or group conversation as this store has it.
#[derive(Clone)]
struct Place {
    entry: String,
    group: Option<String>,
    topic: Option<String>,
    actor: Option<String>,
    bot: Option<String>,
    person: Option<String>,
    generation: i64,
    /// Messages up to here belong to an earlier window.
    floor: i64,
}
#[derive(Clone)]
struct Stage {
    id: String,
    account: String,
    person: Option<String>,
    platform: String,
    native: String,
}
/// A message as this store has it.
#[derive(Clone)]
struct Said {
    id: i64,
    entry: String,
    person: Option<String>,
    message: bool,
}

struct Import {
    source: SqliteConnection,
    columns: BTreeMap<String, BTreeSet<String>>,
    counts: BTreeMap<&'static str, Count>,
    conflicts: Vec<String>,
    known: HashMap<(&'static str, String), Known>,
    touched: Vec<(&'static str, String, String, String)>,
    /// The operator accepted that what cannot be placed stays behind.
    accepted: bool,
    /// Nothing was in the store before, so every number can stay.
    fresh: bool,
    zone: String,
    persons: HashMap<String, String>,
    withheld: HashSet<String>,
    stages: HashMap<String, Stage>,
    accounts: HashMap<String, String>,
    groups: HashMap<String, String>,
    /// The addresses of each space.
    spaces: HashMap<String, Vec<String>>,
    places: HashMap<String, Place>,
    /// Private conversations of somebody forgotten.
    closed: HashSet<String>,
    said: HashMap<i64, Said>,
    /// Messages somebody forgotten wrote, or that were said in their private conversations.
    erased: HashSet<i64>,
    facts: HashMap<i64, (String, i64)>,
    changed: bool,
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

/// Import into an open transaction of the store's writer. Beside the report come the people of the
/// source that are withheld because they were forgotten here, for the history importer.
pub(crate) async fn import(
    db: &mut SqliteConnection,
    copy: &Path,
    found: &super::Contents,
    accepted: bool,
) -> Result<(Value, Vec<String>)> {
    let source = open(copy).await?;
    let mut run = Import::new(source, accepted);
    let result = run.all(db, found).await;
    let withheld = run.withheld.into_iter().collect();
    run.source.close().await?;
    Ok((result?, withheld))
}

impl Import {
    fn new(source: SqliteConnection, accepted: bool) -> Self {
        Self {
            source,
            columns: BTreeMap::new(),
            counts: BTreeMap::new(),
            conflicts: Vec::new(),
            known: HashMap::new(),
            touched: Vec::new(),
            accepted,
            fresh: false,
            zone: std::env::var("DEFAULT_TIMEZONE")
                .ok()
                .filter(|zone| zone.parse::<chrono_tz::Tz>().is_ok())
                .unwrap_or_else(|| "Asia/Shanghai".into()),
            persons: HashMap::new(),
            withheld: HashSet::new(),
            stages: HashMap::new(),
            accounts: HashMap::new(),
            groups: HashMap::new(),
            spaces: HashMap::new(),
            places: HashMap::new(),
            closed: HashSet::new(),
            said: HashMap::new(),
            erased: HashSet::new(),
            facts: HashMap::new(),
            changed: false,
        }
    }

    async fn all(&mut self, db: &mut SqliteConnection, found: &super::Contents) -> Result<Value> {
        self.columns = columns(&mut self.source).await?;
        let last = found.last_event;
        let before: Option<i64> =
            sqlx::query_scalar("SELECT last_event FROM upgrade_imports ORDER BY id DESC LIMIT 1")
                .fetch_optional(&mut *db)
                .await?;
        if before.is_some_and(|before| last < before) {
            return Err(
                "data/yuki.db is older than the one already taken over; put the newer one back"
                    .into(),
            );
        }
        self.fresh = !sqlx::query_scalar::<_, bool>(
            "SELECT EXISTS(SELECT 1 FROM persons) OR EXISTS(SELECT 1 FROM events) OR EXISTS(SELECT 1 FROM memory_facts)",
        )
        .fetch_one(&mut *db)
        .await?;
        self.remembered(db).await?;
        // A message that is only taken over must not be queued to have memories extracted from it.
        let extraction: Option<bool> =
            sqlx::query_scalar("SELECT enabled FROM extraction_policy WHERE id=1")
                .fetch_optional(&mut *db)
                .await?;
        sqlx::query("UPDATE extraction_policy SET enabled=0 WHERE id=1")
            .execute(&mut *db)
            .await?;
        let newest: i64 = sqlx::query_scalar("SELECT coalesce(max(id),0) FROM events")
            .fetch_one(&mut *db)
            .await?;
        self.people(db).await?;
        self.accounts(db).await?;
        self.groups(db).await?;
        self.places(db).await?;
        self.devices(db).await?;
        self.messages(db).await?;
        // Nor is it reflected on: that would ask the model about the whole history.
        sqlx::query(
            "INSERT INTO memory_upkeep_cursors(entry,through) SELECT entry_id,max(id) FROM events
             WHERE id>? AND entry_id IS NOT NULL GROUP BY entry_id
             ON CONFLICT(entry) DO UPDATE SET through=max(through,excluded.through)",
        )
        .bind(newest)
        .execute(&mut *db)
        .await?;
        self.memories(db).await?;
        self.layers(db).await?;
        self.schedules(db).await?;
        self.forgotten_there(db).await?;
        if !self.conflicts.is_empty() {
            return Err(self.conflicts.join("; ").into());
        }
        if self.changed {
            // The names of somebody forgotten here, in what others wrote since.
            crate::privacy::scrub_imported(db).await?;
        }
        self.settle(db).await?;
        if let Some(enabled) = extraction {
            sqlx::query("UPDATE extraction_policy SET enabled=? WHERE id=1")
                .bind(enabled)
                .execute(&mut *db)
                .await?;
        }
        sqlx::query("INSERT INTO upgrade_imports(revision,last_event,at) VALUES(?,?,?)")
            .bind(&found.revision)
            .bind(last)
            .bind(now())
            .execute(&mut *db)
            .await?;
        self.report(found).await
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

    async fn remembered(&mut self, db: &mut SqliteConnection) -> Result<()> {
        for domain in tables::DOMAINS {
            for row in
                sqlx::query("SELECT source,target,given,held FROM upgrade_rows WHERE domain=?")
                    .bind(domain)
                    .fetch_all(&mut *db)
                    .await?
            {
                self.known.insert(
                    (domain, row.try_get("source")?),
                    Known {
                        target: row.try_get("target")?,
                        given: row.try_get("given")?,
                        held: row.try_get("held")?,
                    },
                );
            }
        }
        Ok(())
    }

    /// Compare a source row with the last upgrade and with what stands here now.
    async fn step(
        &mut self,
        db: &mut SqliteConnection,
        domain: &'static str,
        source: &str,
        given: &Value,
        name: impl FnOnce() -> String,
    ) -> Result<Step> {
        let Some(known) = self.known.get(&(domain, source.to_owned())) else {
            return Ok(Step::Insert);
        };
        let Some(before) = &known.given else {
            return Ok(Step::Gone);
        };
        let target = known.target.clone();
        if *before == hash(given) {
            return Ok(Step::Keep(target));
        }
        let held = held(db, domain, &target).await?;
        if held.is_none() {
            return Ok(Step::Gone);
        }
        if held == known.held {
            return Ok(Step::Follow(target));
        }
        self.conflicts.push(format!(
            "{} was changed both by the previous image and here since the last upgrade",
            name()
        ));
        Ok(Step::Keep(target))
    }
    /// Remember a row once everything that may still change it has run.
    fn remember(&mut self, domain: &'static str, source: &str, target: &str, given: &Value) {
        self.changed = true;
        self.touched
            .push((domain, source.to_owned(), target.to_owned(), hash(given)));
    }
    async fn settle(&mut self, db: &mut SqliteConnection) -> Result<()> {
        for (domain, source, target, given) in std::mem::take(&mut self.touched) {
            let held = held(db, domain, &target).await?;
            sqlx::query(
                "INSERT INTO upgrade_rows(domain,source,target,given,held) VALUES(?,?,?,?,?)
                 ON CONFLICT(domain,source) DO UPDATE SET target=excluded.target,given=excluded.given,held=excluded.held",
            )
            .bind(domain)
            .bind(source)
            .bind(target)
            .bind(given)
            .bind(held)
            .execute(&mut *db)
            .await?;
        }
        Ok(())
    }

    /// Every source table with rows: how many were taken over, and what became of the others.
    async fn report(&mut self, found: &super::Contents) -> Result<Value> {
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
        Ok(
            json!({"tables":report,"withheld_people":self.withheld.len(),
            "numbers_kept":self.fresh}),
        )
    }

    /// An execution that has already ended, for rows that must name what they came from. It holds no
    /// model request, budget or work, so nothing can continue it.
    async fn execution(
        &mut self,
        db: &mut SqliteConnection,
        origin: &str,
        entry: &str,
    ) -> Result<String> {
        if let Some(id) = sqlx::query_scalar("SELECT id FROM executions WHERE origin=?")
            .bind(origin)
            .fetch_optional(&mut *db)
            .await?
        {
            return Ok(id);
        }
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
        // The trace says when something ran here. This did not.
        sqlx::query("DELETE FROM control_trace_entries WHERE execution=?")
            .bind(&id)
            .execute(&mut *db)
            .await?;
        Ok(id)
    }
}

/// What this store holds for a row an upgrade wrote, in the parts both sides can change.
async fn held(
    db: &mut SqliteConnection,
    domain: &'static str,
    target: &str,
) -> Result<Option<String>> {
    let statement = match domain {
        "persons" => "SELECT json_array(name,enabled,admin,current_root) FROM persons WHERE id=?",
        "account_assignments" => {
            "SELECT json_array(status,original_person,ingest_eligible) FROM assignments WHERE id=?"
        }
        "space_bindings" => {
            "SELECT json_array(s.space_key,(SELECT json_array(g.enabled,g.stage) FROM recovered_groups g
              WHERE g.namespace='qq' AND g.native_group=json_extract(s.space_key,'$[2]') AND json_extract(s.space_key,'$[0]')='qq'))
             FROM contact_spaces s WHERE s.space_key=?"
        }
        "client_devices" => "SELECT json_array(revoked IS NOT NULL) FROM personal_devices WHERE id=?",
        "memory_facts" => "SELECT json_array(revision,status,title) FROM memory_facts WHERE id=?",
        "memory_resident_sets" => {
            "SELECT json_array(fact_numbers,source,revision) FROM memory_resident_sets WHERE owner_kind||':'||coalesce(owner_space,'')=?"
        }
        "memory_episode_indexes" => {
            "SELECT json_array(memorable,recent,locked,revision) FROM memory_episode_indexes WHERE owner_kind||':'||owner_id=?"
        }
        "memory_profiles" => {
            "SELECT json_array(version,locked) FROM memory_profiles WHERE person||':'||audience=?"
        }
        "automations" => "SELECT json_array(status,version) FROM schedules WHERE id=CAST(? AS INTEGER)",
        // These only ever grow.
        _ => return Ok(Some(String::new())),
    };
    Ok(sqlx::query_scalar::<_, String>(statement)
        .bind(target)
        .fetch_optional(db)
        .await?
        .map(|value| hash(&json!(value))))
}
