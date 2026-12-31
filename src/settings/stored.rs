//! Settings an administrator stored in chat, laid over the environment.
//!
//! The most particular value applies: the person's, then the group's, then the one for everybody,
//! then the environment variable, `yuki.toml` and the Host's default. A stored value is read as
//! its variable is, by the same family and within the same bounds. What upstream applies at once
//! applies here at once; what needs a restart applies from the next start on.
use super::{Env, Settings};
use crate::{Result, config::Config};
use serde::Deserialize;
use sqlx::{Connection, Row, SqliteConnection, sqlite::SqliteConnectOptions};
use std::{
    collections::HashMap,
    future::Future,
    path::{Path, PathBuf},
    sync::{LazyLock, Mutex, RwLock},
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

/// The rows that apply, the most particular last.
fn chosen<'a>(
    rows: impl Iterator<Item = &'a Stored>,
    group: Option<&str>,
    person: Option<&str>,
) -> Vec<&'a Stored> {
    let mut rows: Vec<_> = rows.filter(|row| in_scope(row, group, person)).collect();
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

impl Layer {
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
        let key: Narrow = (
            scope.group.clone().filter(|id| has("group", id)),
            scope.persons.iter().find(|id| has("user", id)).cloned(),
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
    let rows = layer
        .started
        .iter()
        .filter(|row| spec(&row.key).is_some_and(Spec::restarts));
    let env = environment(&layer.base, &chosen(rows, None, None));
    Ok(Box::leak(Box::new(Settings::read(&env)?)))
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

/// Where a turn takes place and who it is for.
pub(crate) async fn scope(conn: &mut SqliteConnection, execution: &str) -> Result<Scope> {
    let row = sqlx::query(
        "SELECT e.space,x.original_actor,coalesce(p.current_root,p.id) AS root FROM main_turns t
         JOIN executions x ON x.id=t.execution JOIN entries e ON e.id=t.conversation
         LEFT JOIN persons p ON p.id=x.original_actor WHERE t.execution=?",
    )
    .bind(execution)
    .fetch_optional(conn)
    .await?;
    let Some(row) = row else {
        return Ok(Scope::default());
    };
    let persons = [
        row.try_get::<Option<String>, _>("root")?,
        row.try_get::<Option<String>, _>("original_actor")?,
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

/// Read what is stored before the configuration is, so what needs a restart takes effect. Returns
/// a notice for each value that no longer reads and is left out: refusing the start over one would
/// leave no chat to correct it in.
pub(crate) async fn start(data: &Path) -> Result<Vec<String>> {
    let file = data.join("core.sqlite");
    let mut stored = Vec::new();
    if file.is_file() {
        let options = SqliteConnectOptions::new().filename(&file).read_only(true);
        let mut conn = SqliteConnection::connect_with(&options).await?;
        // A store from before these settings has no such table until it is migrated.
        let known: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='table' AND name='config_overrides')",
        )
        .fetch_one(&mut conn)
        .await?;
        if known {
            stored = rows(&mut conn).await?;
        }
        conn.close().await?;
    }
    let mut guard = LAYER.write().unwrap();
    let layer = guard.as_mut().ok_or("settings are not loaded")?;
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
    let rows = layer.active().filter(|row| row.key == spec.key);
    if let Some(row) = chosen(rows, group, person).last() {
        return Effective {
            configured: None,
            value: Some(row.value.clone()),
            source: match row.scope.as_str() {
                "user" => "runtime:user",
                "group" => "runtime:group",
                _ => "runtime:global",
            },
        };
    }
    let value = spec
        .variable()
        .and_then(|name| layer.base.text(&name).ok().flatten());
    Effective {
        configured: None,
        source: if value.is_some() { "env" } else { "default" },
        value,
    }
}

/// Whether the next start reads another value than this one did, when `stored` is what is kept.
pub(crate) fn differs(spec: &Spec, stored: Option<&str>) -> bool {
    let guard = LAYER.read().unwrap();
    let declared = guard.as_ref().and_then(|layer| {
        let name = spec.variable()?;
        layer.base.text(&name).ok().flatten()
    });
    drop(guard);
    let next = stored.map(str::to_owned).or(declared);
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
    let config = |settings: &Settings| -> Result<Config> {
        let mut config: Config = toml::from_str(&std::fs::read_to_string(data.join("yuki.toml"))?)?;
        settings.apply(&mut config, data)?;
        if let Some(main) = &config.main {
            main.validate()?;
        }
        config.memory.validate()?;
        Ok(config)
    };
    let after = match config(&settings) {
        Ok(after) => after,
        Err(error) => return Some(plain(error.to_string())),
    };
    if let Some(notice) = settings
        .notices(&after, data)
        .into_iter()
        // Turning the plugins off is what that switch is for, not a reason against it.
        .find(|notice| notice.starts_with(&name) && spec.key != "plugins.enabled")
    {
        return Some(plain(notice));
    }
    // The vector index opens at the start; without one there is nothing to turn on.
    (spec.key == "memory.semantic_enabled"
        && changed.value == "true"
        && config(layer.everybody)
            .is_ok_and(|now| now.memory.mode == crate::memory::embedding::Mode::LexicalOnly))
    .then(|| "has no effect until the memory embedding connection is configured".into())
}

#[cfg(test)]
mod tests {
    use super::*;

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
        assert!(!read_here(spec("memory.dream_enabled").unwrap()));
    }
}
