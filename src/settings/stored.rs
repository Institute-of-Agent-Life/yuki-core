//! Settings an administrator stored in chat, laid over the environment.
//!
//! The most particular value applies: the person's, then the group's, then the one for everybody,
//! then the environment variable, `yuki.toml` and the Host's default. A stored value is read as
//! its variable is, by the same family and within the same bounds. What upstream applies at once
//! applies here at once; what needs a restart applies from the next start on.
use super::{Env, Settings};
use crate::{Result, config::Config};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{Connection, Row, SqliteConnection, sqlite::SqliteConnectOptions};
use std::{
    collections::HashMap,
    future::Future,
    path::{Path, PathBuf},
    sync::{LazyLock, Mutex, OnceLock, RwLock},
};

#[derive(Clone, Copy, Debug, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Mode {
    Hot,
    FutureOnly,
    RestartRequired,
    Immutable,
    Secret,
}

/// One setting as Yuki 4.2.1 declares it.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Spec {
    pub key: String,
    pub display_name: String,
    pub description: String,
    pub aliases: Vec<String>,
    pub value_type: String,
    pub choices: Vec<String>,
    pub allowed_scopes: Vec<String>,
    pub apply_mode: Mode,
    pub sensitive: bool,
    settings_fields: Vec<String>,
    pub category: String,
    /// What it is where nothing sets it: upstream's value, or this Host's own bound of it.
    default: Option<String>,
}

static CATALOG: LazyLock<Vec<Spec>> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../protocol/admin/config-catalog.json"))
        .expect("fixed configuration catalogue")
});

pub(crate) fn catalog() -> &'static [Spec] {
    &CATALOG
}
pub(crate) fn spec(key: &str) -> Option<&'static Spec> {
    CATALOG.iter().find(|spec| spec.key == key)
}

impl Spec {
    /// The environment variable that has this setting.
    fn variable(&self) -> Option<String> {
        self.settings_fields.first().map(|f| f.to_ascii_uppercase())
    }
    fn restarts(&self) -> bool {
        self.apply_mode == Mode::RestartRequired
    }
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct Stored {
    pub key: String,
    pub scope: String,
    pub scope_id: String,
    pub value: String,
}

/// Whose turn a setting is read in.
#[derive(Clone, Debug, Default)]
pub(crate) struct Scope {
    group: Option<String>,
    /// The person as they are now, then as the turn first knew them.
    persons: Vec<String>,
}

tokio::task_local! {
    static SCOPE: Scope;
}

type Narrow = (Option<String>, Option<String>);

struct Layer {
    base: Env,
    data: Option<PathBuf>,
    /// What `yuki.toml` gave this start, by the variable that would replace it, and where it came from.
    file: HashMap<&'static str, (String, &'static str)>,
    stored: Vec<Stored>,
    /// What was stored when the process started. Of these, only what needs a restart is read.
    started: Vec<Stored>,
    everybody: &'static Settings,
    /// Settings of a group or person with values of their own.
    narrow: Mutex<HashMap<Narrow, &'static Settings>>,
}

static LAYER: RwLock<Option<Layer>> = RwLock::new(None);

fn in_scope(row: &Stored, group: Option<&str>, person: Option<&str>) -> bool {
    match row.scope.as_str() {
        "global" => true,
        "group" => group == Some(row.scope_id.as_str()),
        "user" => person == Some(row.scope_id.as_str()),
        _ => false,
    }
}

/// What a group's conversation is made of is shared by everybody in it, so nobody's own value of it
/// applies there.
fn shared(key: &str) -> bool {
    spec(key).is_some_and(|spec| spec.category == "context")
}

/// The rows that apply, the most particular last.
fn chosen<'a>(
    rows: impl Iterator<Item = &'a Stored>,
    group: Option<&str>,
    person: Option<&str>,
) -> Vec<&'a Stored> {
    let mut rows: Vec<_> = rows
        .filter(|row| in_scope(row, group, person))
        .filter(|row| row.scope != "user" || group.is_none() || !shared(&row.key))
        .collect();
    rows.sort_by_key(|row| match row.scope.as_str() {
        "global" => 0,
        "group" => 1,
        _ => 2,
    });
    rows
}

fn environment(base: &Env, rows: &[&Stored]) -> Env {
    let names: Vec<(String, &str)> = rows
        .iter()
        .filter_map(|row| Some((spec(&row.key)?.variable()?, row.value.as_str())))
        .collect();
    base.with(names.iter().map(|(name, value)| (name.as_str(), *value)))
}

/// The settings `yuki.toml` has a place for, as their variables would write them.
fn written(config: &Config) -> HashMap<&'static str, String> {
    let mut found = HashMap::new();
    let mut put = |name, value: Option<String>| {
        if let Some(value) = value {
            found.insert(name, value);
        }
    };
    put("APP_HOST", Some(config.listen.ip().to_string()));
    put("APP_PORT", Some(config.listen.port().to_string()));
    if let Some(main) = &config.main {
        let number = |value: Option<usize>| value.map(|value| value.to_string());
        put(
            "CONTEXT_COMPACT_TRIGGER_TOKENS",
            main.compact_trigger_tokens.map(|value| value.to_string()),
        );
        put(RESULT_CHARACTERS, number(main.result_page_budget));
        put(
            "VISION_MAX_FRAMES_PER_TURN",
            number(main.vision_max_frames_per_turn),
        );
        put("VISION_MAX_PREPARED_BYTES", number(main.media_max_bytes));
    }
    if let Some(search) = &config.search {
        put(
            "WEB_SEARCH_MAX_RESULTS",
            Some(search.max_results.to_string()),
        );
    }
    if let Some(qq) = &config.qq {
        put(
            "MAX_QQ_MESSAGE_CHARS",
            Some(qq.reply.max_qq_message_chars.to_string()),
        );
        put(
            "REPLY_HARD_MAX_MESSAGES",
            Some(qq.reply.hard_max_messages.to_string()),
        );
    }
    if let Some(budget) = &config.reflection_budget {
        let (timezone, calls) = budget.bounds();
        put("MEMORY_SELF_REFLECTION_TIMEZONE", Some(timezone.into()));
        put(
            "MEMORY_SELF_REFLECTION_MAX_DAILY_CALLS",
            Some(calls.to_string()),
        );
        put(
            "MEMORY_SELF_REFLECTION_QUIET_SECONDS",
            budget.quiet_seconds().map(|value| value.to_string()),
        );
    }
    let vectors = config.memory.mode == crate::memory::embedding::Mode::Hybrid;
    put("MEMORY_EMBEDDING_ENABLED", Some(vectors.to_string()));
    put(SEMANTIC, Some(vectors.to_string()));
    if let Some(profile) = &config.memory.embedding {
        put(
            "MEMORY_EMBEDDING_MAX_TEXT_CHARACTERS",
            Some(profile.max_characters.to_string()),
        );
        put(
            "MEMORY_EMBEDDING_WORKER_CLAIM_LIMIT",
            Some(profile.batch_size.to_string()),
        );
    }
    found
}

/// What this start took from `yuki.toml`, once the variables that change it have.
fn file(data: &Path, settings: &Settings) -> Result<HashMap<&'static str, (String, &'static str)>> {
    let mut config = Config::parse(&std::fs::read_to_string(data.join("yuki.toml"))?)?;
    let raw = written(&config);
    settings.apply(&mut config, data)?;
    Ok(written(&config)
        .into_iter()
        .map(|(name, value)| {
            let source = if raw.get(name) == Some(&value) {
                "yuki.toml"
            } else {
                "env"
            };
            (name, (value, source))
        })
        .collect())
}

const RESULT_BUDGET: &str = "TOOLING_RESULT_TOKEN_BUDGET";
const RESULT_CHARACTERS: &str = "AGENT_TOOL_RESULT_MAX_CHARACTERS";
const SEMANTIC: &str = "MEMORY_SEMANTIC_ENABLED";

/// Whether this start opened the vector index. It does so once, and no setting opens it later.
static VECTORS: OnceLock<bool> = OnceLock::new();

pub(crate) fn vectors(open: bool) {
    let _ = VECTORS.set(open);
}

impl Layer {
    /// What a setting is where nothing is stored for it, and what says so.
    fn below(&self, spec: &Spec) -> Option<(String, &'static str)> {
        let name = spec.variable()?;
        if let Some(value) = self.base.text(&name).ok().flatten() {
            return Some((value, "env"));
        }
        if let Some(found) = self.file.get(name.as_str()) {
            return Some(found.clone());
        }
        spec.default.clone().map(|value| (value, "default"))
    }
    /// The settings this start was made of.
    fn of_start(&self) -> Result<Settings> {
        let rows = self
            .started
            .iter()
            .filter(|row| spec(&row.key).is_some_and(Spec::restarts));
        Settings::read(&environment(&self.base, &chosen(rows, None, None)))
    }
    /// The value in force for these people, and where it comes from.
    fn value(
        &self,
        spec: &Spec,
        group: Option<&str>,
        person: Option<&str>,
    ) -> Option<(String, &'static str)> {
        // A result budget replaces the character limit wherever either was set.
        if spec.variable().as_deref() == Some(RESULT_CHARACTERS) {
            let budget = CATALOG
                .iter()
                .find(|other| other.variable().as_deref() == Some(RESULT_BUDGET))?;
            let set = self.active().any(|row| row.key == budget.key)
                || matches!(self.base.text(RESULT_BUDGET), Ok(Some(_)));
            if set && let Some((value, _)) = self.value(budget, group, person) {
                return Some((value, "tooling.result_token_budget"));
            }
        }
        let rows = self.active().filter(|row| row.key == spec.key);
        if let Some(row) = chosen(rows, group, person).last() {
            let source = match row.scope.as_str() {
                "user" => "runtime:user",
                "group" => "runtime:group",
                _ => "runtime:global",
            };
            return Some((row.value.clone(), source));
        }
        self.below(spec)
    }
    /// The rows in force now: of the settings that need a restart, those of the last start.
    fn active(&self) -> impl Iterator<Item = &Stored> {
        let restarts = |row: &&Stored| spec(&row.key).is_some_and(Spec::restarts);
        self.started
            .iter()
            .filter(restarts)
            .chain(self.stored.iter().filter(move |row| !restarts(row)))
    }
    /// A changed setting keeps the settings it replaces: a turn under way still reads them, and
    /// changes are as rare as the messages that ask for them.
    fn build(&self, group: Option<&str>, person: Option<&str>) -> Result<&'static Settings> {
        let env = environment(&self.base, &chosen(self.active(), group, person));
        Ok(Box::leak(Box::new(Settings::read(&env)?)))
    }
    fn at(&self, scope: &Scope) -> &'static Settings {
        let has = |kind: &str, id: &str| {
            self.stored
                .iter()
                .any(|row| row.scope == kind && row.scope_id == id)
        };
        let person = scope.persons.iter().find(|id| has("user", id)).cloned();
        // A person's own values are not all read in a group, whether or not it has values itself.
        let group = scope.group.clone();
        let key: Narrow = (
            group.filter(|id| person.is_some() || has("group", id)),
            person,
        );
        if key == (None, None) {
            return self.everybody;
        }
        let mut narrow = self.narrow.lock().unwrap();
        if let Some(found) = narrow.get(&key) {
            return found;
        }
        // Every stored value was read when it was stored, so this only fails on a damaged row.
        let found = self
            .build(key.0.as_deref(), key.1.as_deref())
            .unwrap_or(self.everybody);
        narrow.insert(key, found);
        found
    }
}

pub(super) fn load(read: impl FnOnce() -> Env) -> Result<()> {
    let mut layer = LAYER.write().unwrap();
    if layer.is_none() {
        let base = read();
        let everybody = Box::leak(Box::new(Settings::read(&base)?));
        *layer = Some(Layer {
            base,
            data: None,
            file: HashMap::new(),
            stored: Vec::new(),
            started: Vec::new(),
            everybody,
            narrow: Mutex::default(),
        });
    }
    Ok(())
}

pub(super) fn current() -> Option<&'static Settings> {
    let layer = LAYER.read().unwrap();
    let layer = layer.as_ref()?;
    Some(
        SCOPE
            .try_with(|scope| layer.at(scope))
            .unwrap_or(layer.everybody),
    )
}

/// What the configuration of this start is made of. What applies at once is left to the places that
/// read it, so that it can be taken back without a restart.
pub(crate) fn of_start() -> Result<&'static Settings> {
    let guard = LAYER.read().unwrap();
    let Some(layer) = guard.as_ref() else {
        return Ok(super::get());
    };
    Ok(Box::leak(Box::new(layer.of_start()?)))
}

/// The settings a group has, whoever speaks in it.
pub(crate) fn of_group(group: Option<&str>) -> &'static Settings {
    let scope = Scope {
        group: group.map(str::to_owned),
        persons: Vec::new(),
    };
    let layer = LAYER.read().unwrap();
    layer.as_ref().map_or_else(super::get, |l| l.at(&scope))
}

/// The settings of the group a conversation belongs to, or everybody's in a private one.
pub(crate) async fn of_entry(
    conn: &mut SqliteConnection,
    entry: &str,
) -> Result<&'static Settings> {
    let space: Option<Option<String>> = sqlx::query_scalar("SELECT space FROM entries WHERE id=?")
        .bind(entry)
        .fetch_optional(conn)
        .await?;
    Ok(of_group(space.flatten().as_deref()))
}

/// Where something runs and whose settings it runs with: who sent its message, else the owner of its
/// schedule or of its Work. That gives nobody a right: who may do what is asked elsewhere.
pub(crate) async fn scope(conn: &mut SqliteConnection, execution: &str) -> Result<Scope> {
    let row = sqlx::query(
        "SELECT e.space,p.id AS person,coalesce(p.current_root,p.id) AS root FROM executions x
         LEFT JOIN main_turns t ON t.execution=x.id LEFT JOIN events v ON v.id=x.source
         LEFT JOIN schedule_occurrences o ON o.id=x.source_occurrence
         LEFT JOIN work_nodes w ON w.id=x.work_id LEFT JOIN work_nodes top ON top.id=w.root
         LEFT JOIN executions first ON first.id=top.owner_execution
         LEFT JOIN schedule_occurrences due ON due.id=first.source_occurrence
         JOIN entries e ON e.id=coalesce(t.conversation,v.entry_id,w.entry)
         LEFT JOIN persons p ON p.id=coalesce(x.original_actor,o.owner,first.original_actor,due.owner)
         WHERE x.id=?",
    )
    .bind(execution)
    .fetch_optional(conn)
    .await?;
    let Some(row) = row else {
        return Ok(Scope::default());
    };
    let persons = [
        row.try_get::<Option<String>, _>("root")?,
        row.try_get::<Option<String>, _>("person")?,
    ];
    Ok(Scope {
        group: row.try_get("space")?,
        persons: persons.into_iter().flatten().collect(),
    })
}

/// The scope this is asked in, to carry into another task or to the writer.
pub(crate) fn here() -> Scope {
    SCOPE.try_with(Clone::clone).unwrap_or_default()
}

pub(crate) fn within<F: Future>(scope: Scope, work: F) -> impl Future<Output = F::Output> {
    SCOPE.scope(scope, work)
}

pub(crate) async fn rows(conn: &mut SqliteConnection) -> Result<Vec<Stored>> {
    sqlx::query("SELECT key,scope,scope_id,value FROM config_overrides ORDER BY key,scope,scope_id")
        .fetch_all(conn)
        .await?
        .iter()
        .map(|row| {
            Ok(Stored {
                key: row.try_get("key")?,
                scope: row.try_get("scope")?,
                scope_id: row.try_get("scope_id")?,
                value: row.try_get("value")?,
            })
        })
        .collect()
}

/// The switches this Host had on before upstream's default turned them off. Until the store is migrated, that is read
/// as the migration will.
async fn kept(conn: &mut SqliteConnection) -> Result<Vec<String>> {
    const MIGRATION: &str = include_str!("../../migrations/0251_kept_switches.sql");
    let before: bool =
        sqlx::query_scalar("SELECT coalesce(max(version),0)<251 FROM _sqlx_migrations")
            .fetch_one(&mut *conn)
            .await?;
    let marks: Vec<(String, String)> = if before {
        let found = MIGRATION
            .split_once("INSERT INTO core_meta(key,value)")
            .ok_or("invalid migration")?
            .1;
        sqlx::query_as(found).fetch_all(conn).await?
    } else {
        sqlx::query_as("SELECT key,value FROM core_meta WHERE key LIKE 'setting-kept:%'")
            .fetch_all(conn)
            .await?
    };
    Ok(marks
        .iter()
        .filter_map(|(key, _)| key.strip_prefix("setting-kept:"))
        .map(str::to_owned)
        .collect())
}

/// Read what is stored before the configuration is, so what needs a restart takes effect. Returns
/// a notice for each value that no longer reads and is left out: refusing the start over one would
/// leave no chat to correct it in.
pub(crate) async fn start(data: &Path) -> Result<Vec<String>> {
    let database = data.join("core.sqlite");
    let (mut stored, mut on) = (Vec::new(), Vec::new());
    if database.is_file() {
        let options = SqliteConnectOptions::new()
            .filename(&database)
            .read_only(true);
        let mut conn = SqliteConnection::connect_with(&options).await?;
        // A store from before these settings has no such table until it is migrated.
        let known: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='table' AND name='config_overrides')",
        )
        .fetch_one(&mut conn)
        .await?;
        if known {
            stored = rows(&mut conn).await?;
            on = kept(&mut conn).await?;
        }
        conn.close().await?;
    }
    let mut guard = LAYER.write().unwrap();
    let layer = guard.as_mut().ok_or("settings are not loaded")?;
    on.retain(|name| matches!(layer.base.text(name), Ok(None)));
    if !on.is_empty() {
        layer.base = layer
            .base
            .with(on.iter().map(|name| (name.as_str(), "true")));
        // What this Host reads is known by reading it.
        Settings::read(&layer.base)?;
    }
    let mut notices = Vec::new();
    stored.retain(|row| {
        let reads = spec(&row.key).is_some_and(|spec| spec.variable().is_some())
            && Settings::read(&environment(&layer.base, &[row])).is_ok();
        if !reads {
            notices.push(format!("the stored value of {} is not used", row.key));
        }
        reads
    });
    layer.data = Some(data.into());
    layer.started.clone_from(&stored);
    layer.stored = stored;
    // A file that cannot be read is refused where the start reads it.
    layer.file = layer
        .of_start()
        .and_then(|settings| file(data, &settings))
        .unwrap_or_default();
    layer.everybody = layer.build(None, None)?;
    layer.narrow.lock().unwrap().clear();
    Ok(notices)
}

/// Read what is stored again, after a change to it was committed.
pub(crate) async fn refresh(conn: &mut SqliteConnection) -> Result<()> {
    let stored = rows(conn).await?;
    let mut guard = LAYER.write().unwrap();
    let Some(layer) = guard.as_mut() else {
        return Ok(());
    };
    layer.stored = stored;
    layer.everybody = layer.build(None, None)?;
    layer.narrow.lock().unwrap().clear();
    Ok(())
}

/// `refresh`, for a change that was committed through the store.
pub(crate) async fn reread(store: &crate::store::Store) -> Result<()> {
    let mut reader = store.readers().acquire().await?;
    refresh(&mut reader).await
}

/// A merged person's own values go to the person they became, with the changes that can be taken
/// back; where both have a value, the one that person has stays and the other goes.
pub(crate) async fn merge(
    conn: &mut SqliteConnection,
    source: &str,
    target: &str,
) -> Result<Vec<Value>> {
    for sql in [
        "UPDATE chat_changes SET detail=json_set(detail,'$.scope_id',?2)
         WHERE command LIKE 'config %' AND json_extract(detail,'$.scope')='user' AND json_extract(detail,'$.scope_id')=?1
         AND NOT EXISTS(SELECT 1 FROM config_overrides o WHERE o.key=chat_changes.target AND o.scope='user' AND o.scope_id=?2)
         AND NOT EXISTS(SELECT 1 FROM config_versions v WHERE v.key=chat_changes.target AND v.scope='user' AND v.scope_id=?2)",
        // The person took their own value back earlier, and that count now has another value behind it.
        "UPDATE config_versions SET version=version+1 WHERE scope='user' AND scope_id=?2
         AND key IN(SELECT key FROM config_overrides WHERE scope='user' AND scope_id=?1)
         AND key NOT IN(SELECT key FROM config_overrides WHERE scope='user' AND scope_id=?2)",
        "UPDATE OR IGNORE config_versions SET scope_id=?2 WHERE scope='user' AND scope_id=?1
         AND key NOT IN(SELECT key FROM config_overrides WHERE scope='user' AND scope_id=?2)",
        "UPDATE OR IGNORE config_overrides SET scope_id=?2 WHERE scope='user' AND scope_id=?1",
    ] {
        sqlx::query(sql)
            .bind(source)
            .bind(target)
            .execute(&mut *conn)
            .await?;
    }
    let dropped: Vec<(String, String)> = sqlx::query_as(
        "SELECT key,value FROM config_overrides WHERE scope='user' AND scope_id=? ORDER BY key",
    )
    .bind(source)
    .fetch_all(&mut *conn)
    .await?;
    for sql in [
        "DELETE FROM config_overrides WHERE scope='user' AND scope_id=?",
        "DELETE FROM config_versions WHERE scope='user' AND scope_id=?",
    ] {
        sqlx::query(sql).bind(source).execute(&mut *conn).await?;
    }
    Ok(dropped
        .into_iter()
        .map(|(key, value)| json!({"key":key,"value":value}))
        .collect())
}

/// What a setting is for these people now.
pub(crate) struct Effective {
    /// Only whether there is one, for what is not shown.
    pub configured: Option<bool>,
    pub value: Option<String>,
    pub source: &'static str,
}

pub(crate) fn effective(spec: &Spec, group: Option<&str>, person: Option<&str>) -> Effective {
    let guard = LAYER.read().unwrap();
    let Some(layer) = guard.as_ref() else {
        return Effective {
            configured: None,
            value: None,
            source: "default",
        };
    };
    if spec.sensitive || spec.apply_mode == Mode::Secret {
        let name = match spec.key.as_str() {
            "database.url" => "DATABASE_URL",
            "groups.startup_enabled" => "ENABLED_GROUPS",
            "web.tavily_api_key" => "TAVILY_API_KEY",
            "onebot.access_token" => "ONEBOT_ACCESS_TOKEN",
            "vision.api_key" => "VISION_API_KEY",
            "asr.api_key" => "ASR_API_KEY",
            _ => "",
        };
        let set = matches!(layer.base.text(name), Ok(Some(_)));
        return Effective {
            configured: Some(set),
            value: None,
            source: if set { "env" } else { "default" },
        };
    }
    let found = layer.value(spec, group, person);
    Effective {
        configured: None,
        source: found.as_ref().map_or("default", |(_, source)| *source),
        value: found.map(|(value, _)| value),
    }
}

/// Whether the next start reads another value than this one did, when `stored` is what is kept.
pub(crate) fn differs(spec: &Spec, stored: Option<&str>) -> bool {
    let guard = LAYER.read().unwrap();
    let below = guard.as_ref().and_then(|layer| layer.below(spec));
    drop(guard);
    let next = stored.map(str::to_owned).or(below.map(|(value, _)| value));
    let now = effective(spec, None, None).value;
    !same(next.as_deref(), now.as_deref())
}

/// Two spellings of one value: "5" and "5.0", "True" and "true".
fn same(one: Option<&str>, other: Option<&str>) -> bool {
    match (one, other) {
        (Some(one), Some(other)) => {
            one.eq_ignore_ascii_case(other)
                || matches!((one.parse::<f64>(), other.parse::<f64>()), (Ok(a), Ok(b)) if a == b)
        }
        (None, None) => true,
        _ => false,
    }
}

/// Whether anything here reads this setting.
pub(crate) fn read_here(spec: &Spec) -> bool {
    let Some(name) = spec.variable() else {
        return false;
    };
    static READ: LazyLock<Env> = LazyLock::new(|| {
        let env = Env::default();
        Settings::read(&env).expect("no variable is set");
        env
    });
    READ.reads(&name)
}

/// Why a new set of stored values cannot take effect: a bound it breaks, or what this deployment
/// lacks for it. The words name no value.
pub(crate) fn objection(spec: &Spec, next: &[Stored], changed: &Stored) -> Option<String> {
    let guard = LAYER.read().unwrap();
    let layer = guard.as_ref()?;
    let name = spec.variable()?;
    let everybody = chosen(next.iter(), None, None);
    let mut rows = everybody.clone();
    if changed.scope != "global" {
        rows.push(changed);
    }
    let plain = |text: String| {
        text.strip_prefix(&name)
            .map_or(text.clone(), |rest| rest.trim().to_owned())
    };
    let settings = match Settings::read(&environment(&layer.base, &rows)) {
        Ok(settings) => settings,
        Err(error) => return Some(plain(error.to_string())),
    };
    let data = layer.data.as_deref()?;
    // What another program says of a file may quote it: only our own reasons are repeated.
    let file = || -> Result<Config> {
        let mut config = Config::parse(&std::fs::read_to_string(data.join("yuki.toml"))?)?;
        settings.apply(&mut config, data)?;
        Ok(config)
    };
    let after = match file() {
        Ok(after) => after,
        Err(error) => return Some(plain(crate::said(error.as_ref()))),
    };
    // These reasons are fixed sentences of the validation itself.
    let valid = after.main_valid().and_then(|()| after.memory.validate());
    if let Err(error) = valid {
        return Some(plain(error.to_string()));
    }
    if name == RESULT_CHARACTERS && settings.context.result_page.is_some() {
        return Some("has no effect while tooling.result_token_budget is set".into());
    }
    if let Some(notice) = settings
        .notices(&after, data)
        .into_iter()
        // Turning the plugins off is what that switch is for, not a reason against it.
        .find(|notice| notice.starts_with(&name) && spec.key != "plugins.enabled")
    {
        return Some(plain(notice));
    }
    // Without the vector index there is nothing to turn on. An earlier false does not close it.
    (name == SEMANTIC && changed.value == "true" && VECTORS.get() == Some(&false))
        .then(|| "has no effect until the memory embedding connection is configured".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn a_host_that_had_plugins_on_keeps_them_on() {
        crate::commands::tests::opened("kept-switches", async |db| {
            assert_eq!(kept(db).await?, [] as [String; 0]);
            // The store of a start before the switch was off by default, before it is migrated and after.
            sqlx::raw_sql(
                r#"DELETE FROM _sqlx_migrations WHERE version>=251;
                 INSERT INTO core_meta(key,value) VALUES('plugin-install:env','{"namespace":"official.env"}')"#,
            )
            .execute(&mut *db)
            .await?;
            assert_eq!(kept(db).await?, [] as [String; 0]);
            sqlx::raw_sql(
                r#"INSERT INTO core_meta(key,value) VALUES('plugin-install:joins','{"namespace":"mine","participation":{}}')"#,
            )
            .execute(&mut *db)
            .await?;
            let both = [
                "PLUGIN_SYSTEM_ENABLED",
                "CONVERSATION_SEMANTIC_PARTICIPATION_ENABLED",
            ];
            assert_eq!(kept(db).await?, both);
            // Apply through SQLx so kept() sees the recorded version after migration.
            let migration = sqlx::migrate::Migration::new(
                251,
                "kept switches".into(),
                sqlx::migrate::MigrationType::Simple,
                include_str!("../../migrations/0251_kept_switches.sql").into(),
                false,
            );
            sqlx::migrate::Migrate::apply(db, &migration).await?;
            sqlx::raw_sql("DELETE FROM core_meta WHERE key LIKE 'plugin-install:%'")
                .execute(&mut *db)
                .await?;
            let mut persisted = kept(db).await?;
            persisted.sort();
            assert_eq!(persisted, [both[1], both[0]]);
            Ok(())
        })
        .await;
    }

    fn stored(key: &str, scope: &str, id: &str, value: &str) -> Stored {
        Stored {
            key: key.into(),
            scope: scope.into(),
            scope_id: id.into(),
            value: value.into(),
        }
    }

    fn layer(base: &[(&str, &str)], started: Vec<Stored>, stored: Vec<Stored>) -> Layer {
        let base = Env::new(base.iter().map(|(n, v)| ((*n).into(), (*v).into())));
        let everybody = Box::leak(Box::new(Settings::read(&base).unwrap()));
        let mut layer = Layer {
            base,
            data: None,
            file: HashMap::new(),
            stored,
            started,
            everybody,
            narrow: Mutex::default(),
        };
        layer.everybody = layer.build(None, None).unwrap();
        layer
    }

    #[test]
    fn the_most_particular_value_applies_and_the_environment_is_below_them() {
        let key = "memory.context_limit_per_entity";
        let layer = layer(
            &[("MEMORY_CONTEXT_LIMIT_PER_ENTITY", "7")],
            Vec::new(),
            vec![
                stored(key, "user", "p", "9"),
                stored(key, "group", "g", "8"),
            ],
        );
        let limit = |group: Option<&str>, person: Option<&str>| {
            let scope = Scope {
                group: group.map(str::to_owned),
                persons: person.iter().map(|p| (*p).to_owned()).collect(),
            };
            layer.at(&scope).retrieval.context_limit
        };
        assert_eq!(limit(None, None), 7);
        assert_eq!(limit(Some("g"), None), 8);
        assert_eq!(limit(Some("g"), Some("p")), 9);
        assert_eq!(limit(Some("other"), Some("other")), 7);
    }

    #[test]
    fn a_setting_nothing_sets_has_upstreams_default() {
        let trigger = spec("context.compact_trigger_tokens").unwrap();
        let unset = layer(&[], Vec::new(), Vec::new());
        assert_eq!(unset.below(trigger), Some(("96000".into(), "default")));
        let set = layer(
            &[("CONTEXT_COMPACT_TRIGGER_TOKENS", "7")],
            Vec::new(),
            Vec::new(),
        );
        assert_eq!(set.below(trigger), Some(("7".into(), "env")));
    }

    #[test]
    fn a_group_never_reads_a_persons_own_compaction_trigger() {
        let key = "context.compact_trigger_tokens";
        let layer = layer(
            &[],
            Vec::new(),
            vec![
                stored(key, "global", "", "2097153"),
                stored(key, "group", "g", "1"),
                stored(key, "user", "p", "70000"),
            ],
        );
        let trigger = |group: Option<&str>| {
            let scope = Scope {
                group: group.map(str::to_owned),
                persons: vec!["p".into()],
            };
            layer.at(&scope).context.compact_trigger
        };
        assert_eq!(trigger(None), Some(70000));
        assert_eq!(trigger(Some("g")), Some(1));
        assert_eq!(trigger(Some("other")), Some(2_097_153));
    }

    #[test]
    fn what_needs_a_restart_keeps_the_value_of_the_start() {
        let key = "web.timeout_seconds";
        let layer = layer(
            &[],
            vec![stored(key, "global", "", "11")],
            vec![stored(key, "global", "", "12")],
        );
        assert_eq!(layer.everybody.web.timeout.as_secs(), 11);
    }

    #[test]
    fn every_setting_names_a_variable_or_is_protected() {
        assert_eq!(catalog().len(), 148);
        for spec in catalog() {
            let protected = matches!(spec.apply_mode, Mode::Immutable | Mode::Secret);
            assert!(protected || spec.settings_fields.len() == 1, "{}", spec.key);
        }
        assert!(read_here(spec("reply.delay_min_seconds").unwrap()));
        assert!(!read_here(spec("vision.thinking_budget").unwrap()));
        assert!(read_here(spec("memory.dream_enabled").unwrap()));
    }

    #[test]
    fn the_value_in_force_is_shown_with_what_says_so() {
        let text = "format_version=1\nlisten='127.0.0.1:0'\n[memory]\nmode='lexical-only'\n\
                    [reflection_budget]\nmax_daily_calls=5\n";
        let mut layer = layer(
            &[(RESULT_BUDGET, "900"), (RESULT_CHARACTERS, "700")],
            Vec::new(),
            Vec::new(),
        );
        layer.file = written(&Config::parse(text).unwrap())
            .into_iter()
            .map(|(name, value)| (name, (value, "yuki.toml")))
            .collect();
        let shown = |key: &str| layer.value(spec(key).unwrap(), None, None);
        let file = |value: &str| Some((value.to_owned(), "yuki.toml"));
        assert_eq!(shown("memory.self_reflection_max_daily_calls"), file("5"));
        assert_eq!(shown("memory.semantic_enabled"), file("false"));
        assert_eq!(
            shown("agent.tool_result_max_characters"),
            Some(("900".into(), "tooling.result_token_budget"))
        );
        let default = |value: &str| Some((value.to_owned(), "default"));
        assert_eq!(shown("reply.delay_min_seconds"), default("1.0"));
        assert_eq!(
            shown("memory.self_reflection_schedule_hours"),
            default("4,12,20")
        );
        assert_eq!(shown("tooling.result_item_limit"), None);
    }

    #[tokio::test]
    async fn a_schedule_and_a_work_run_with_their_owners_settings() {
        use crate::commands::tests::{ALICE, opened};
        opened("owner-settings", async |db| {
            let due = scope(db, "due").await?;
            assert_eq!(due.group.as_deref(), Some(r#"["qq","qq","700"]"#));
            assert_eq!(due.persons.last().map(String::as_str), Some(ALICE));
            let worker = scope(db, "worker").await?;
            assert_eq!(worker.group, None);
            assert_eq!(worker.persons.last().map(String::as_str), Some(ALICE));
            Ok(())
        })
        .await;
    }

    #[test]
    fn a_file_that_cannot_be_read_is_named_by_its_line_alone() {
        let error = Config::parse("format_version=1\nkey = private-value\n")
            .err()
            .unwrap();
        assert_eq!(
            crate::said(error.as_ref()),
            "yuki.toml cannot be read: see line 2"
        );
    }
}
