mod schema;

use crate::Result;
use serde::Serialize;
use serde_json::{Value, json};
use sqlx::sqlite::{SqliteConnectOptions, SqliteJournalMode, SqlitePoolOptions, SqliteSynchronous};
use sqlx::{Connection, Row, SqliteConnection, SqlitePool};
use std::future::Future;
use std::path::{Path, PathBuf};
use std::sync::{
    Arc,
    atomic::{AtomicBool, AtomicU64, Ordering},
};
use std::time::Duration;
use tokio::sync::{broadcast, mpsc, oneshot};

#[derive(Debug)]
struct EmbeddedMigrations;
type MigrationFuture =
    std::pin::Pin<Box<dyn Future<Output = Result<Vec<sqlx::migrate::Migration>>> + Send>>;
impl sqlx::migrate::MigrationSource<'static> for EmbeddedMigrations {
    fn resolve(self) -> MigrationFuture {
        Box::pin(async { Ok(include!(concat!(env!("OUT_DIR"), "/migrations.rs"))) })
    }
}

fn options(data: &Path) -> SqliteConnectOptions {
    SqliteConnectOptions::new()
        .filename(data.join("core.sqlite"))
        .foreign_keys(true)
        .busy_timeout(Duration::from_secs(5))
}

pub async fn bootstrap(data: &Path) -> Result<i64> {
    crate::memory::index::register()?;
    crate::upgrade::whole(data).await?;
    let mut connection = SqliteConnection::connect_with(
        &options(data)
            .create_if_missing(true)
            .journal_mode(SqliteJournalMode::Wal)
            .synchronous(SqliteSynchronous::Full),
    )
    .await?;
    let result = async {
        sqlx::migrate::Migrator::new(EmbeddedMigrations)
            .await?
            .run(&mut connection)
            .await?;
        let version = sqlx::query_scalar("SELECT MAX(version) FROM _sqlx_migrations WHERE success")
            .fetch_one(&mut connection)
            .await?;
        Ok(version)
    }
    .await;
    // Migration errors must also wait for the SQLite worker to release the database.
    connection.close().await?;
    result
}

/// Name the character of a stopped, migrated store, unless it already has one.
pub async fn name_character(data: &Path, name: &str) -> Result<serde_json::Value> {
    let mut connection =
        SqliteConnection::connect_with(&options(data).synchronous(SqliteSynchronous::Full)).await?;
    let result = async {
        let mut tx = connection.begin().await?;
        let character = crate::operator::domain::name_character(&mut tx, name).await?;
        tx.commit().await?;
        Ok(character)
    }
    .await;
    connection.close().await?;
    result
}

/// Apply to a stopped, migrated store what a person decided about its plugins, whole or not at all.
pub(crate) async fn decide_plugins(
    data: &Path,
    installs: &[crate::host::Install],
    declared: &[Value],
    body: &Value,
) -> Result<Value> {
    let mut connection =
        SqliteConnection::connect_with(&options(data).synchronous(SqliteSynchronous::Full)).await?;
    let result = async {
        let mut tx = connection.begin().await?;
        let done =
            crate::operator::domain::plugins::decide(&mut tx, installs, declared, body).await?;
        tx.commit().await?;
        Ok(done)
    }
    .await;
    connection.close().await?;
    result
}

/// Fill a new, bootstrapped store with what a Python Yuki knew, whole or not at all, and check it. The
/// caller owns the directory it is in.
pub(crate) async fn take_over(
    data: &Path,
    copy: &Path,
    found: &crate::upgrade::Contents,
    mark: &crate::upgrade::Mark<'_>,
) -> Result<serde_json::Value> {
    let mut connection =
        SqliteConnection::connect_with(&options(data).synchronous(SqliteSynchronous::Full)).await?;
    let result = async {
        let mut tx = connection.begin().await?;
        let taken = crate::upgrade::import(&mut tx, copy, found, mark).await?;
        tx.commit().await?;
        let integrity: Vec<String> = sqlx::query_scalar("PRAGMA integrity_check")
            .fetch_all(&mut connection)
            .await?;
        let dangling: i64 = sqlx::query_scalar("SELECT count(*) FROM pragma_foreign_key_check")
            .fetch_one(&mut connection)
            .await?;
        if integrity != ["ok"] || dangling != 0 {
            return Err("the new store fails its check".into());
        }
        Ok(taken)
    }
    .await;
    connection.close().await?;
    result
}

/// The upgrade that filled this store and the digest of what it read; None in any other store.
pub(crate) async fn upgraded(data: &Path) -> Option<(String, String)> {
    let mut connection = SqliteConnection::connect_with(&options(data)).await.ok()?;
    let mark = sqlx::query_as("SELECT operation,source_sha256 FROM upgrade_imports")
        .fetch_optional(&mut connection)
        .await
        .ok()
        .flatten();
    connection.close().await.ok()?;
    mark
}

async fn read_pool(data: &Path) -> Result<SqlitePool> {
    Ok(SqlitePoolOptions::new()
        .max_connections(2)
        .connect_with(options(data).read_only(true))
        .await?)
}

pub enum Mutation {
    Control(
        Arc<crate::operator::domain::Service>,
        Box<crate::operator::domain::Request>,
    ),
    ProfileConfig(
        Arc<crate::model::profile_store::Service>,
        Box<crate::model::profile_store::Request>,
    ),
    ParticipationQq(Vec<String>, Vec<(String, String, String, bool)>),
    /// The QQ accounts of Yuki's that are connected now.
    QqConnections(Vec<String>),
    /// The execution, its actor, the operation, and whether the call changes nothing.
    ToolBudget(String, String, String, bool),
    Personal(Box<crate::host::personal::Request>),
    Host(Box<crate::host::Change>),
    Tool(Box<crate::tools::Change>),
    Work(Box<crate::work::Call>),
    Delegation(crate::work::delegation::Change),
    WorkSignal(crate::work::signal::Action),
    Vector(Box<crate::memory::embedding::Change>),
    Media(Box<crate::media::Change>),
    Extraction(Box<crate::memory::extract::Change>),
    Memory(Box<crate::memory::Change>),
    Command(Box<crate::commands::Change>),
    History(Box<crate::history::Change>),
    Social(Box<crate::social::Change>),
    Main(
        Arc<crate::runtime::main::Config>,
        Box<crate::runtime::main::Change>,
    ),
    SeedPausedGroup(String, String, String),
    RecoverGroup(Box<crate::ingress::group_recovery::Recovery>),
    DisableGroup(Box<crate::ingress::group_recovery::Disable>),
    /// The stages, as a JSON list, of the Bots online.
    TakeContacts(String, Vec<crate::ingress::takeover::Contact>),
    TakeGroup(Box<crate::ingress::takeover::Takeover>),
    LimitSwitch(Box<crate::ingress::limits::Switch>),
    Privacy(crate::privacy::Action),
    /// Deleted saves that are in no file, if these are all the used places.
    SecretsRemoved {
        ids: Vec<String>,
        checked: Vec<String>,
    },
    /// A place of command credentials, the spelling it was found under, and whether it was used.
    SecretPlace {
        place: String,
        spelling: String,
        used: bool,
    },
    /// Forgotten people and deleted names that are out of this place.
    SecretPlaceSettled {
        place: String,
        used: bool,
        people: Vec<String>,
        names: Vec<(String, String)>,
    },
    SecretPlaceGone(String),
    Search(Box<crate::model::search::Change>),
    Drawing(Box<crate::model::drawing::Change>),
    Model(Box<crate::model::attempt::Action>),
    Effect(crate::runtime::effects::Action),
    ObserveQqAccount(String, String),
    RenameGroup(crate::ingress::group_recovery::Group, String),
    Ingress(Box<crate::ingress::admit::Admission>),
    Claim(i64),
    Entry(crate::identity::entry::Action),
    Assignment(crate::identity::assignment::Action),
    Person(crate::identity::person::Change),
    /// Days a trace entry is kept, or the database's own time.
    TraceRetention(Option<i64>),
    SetLabel(String),
    #[cfg(test)]
    Invalid,
}

trait Driver: Send + 'static {
    fn info(&mut self) -> impl Future<Output = Result<Value>> + Send;
    fn begin(&mut self) -> impl Future<Output = Result<()>> + Send;
    fn apply(&mut self, action: &Mutation) -> impl Future<Output = Result<Value>> + Send;
    fn commit(&mut self) -> impl Future<Output = Result<()>> + Send;
    fn rollback(&mut self) -> impl Future<Output = Result<()>> + Send;
    fn close(&mut self) -> impl Future<Output = Result<()>> + Send;
    fn reopen(&mut self) -> impl Future<Output = Result<()>> + Send;
}

struct SqliteDriver {
    data: PathBuf,
    connection: Option<SqliteConnection>,
    close_uncertain: bool,
    has_reference_index: bool,
}
impl SqliteDriver {
    async fn open(data: &Path) -> Result<Self> {
        let mut connection = SqliteConnection::connect_with(
            &options(data)
                .journal_mode(SqliteJournalMode::Wal)
                .synchronous(SqliteSynchronous::Full),
        )
        .await?;
        let has_reference_index =
            sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM retrieval_profiles)")
                .fetch_one(&mut connection)
                .await?;
        Ok(Self {
            has_reference_index,
            data: data.into(),
            connection: Some(connection),
            close_uncertain: false,
        })
    }
    fn connection(&mut self) -> &mut SqliteConnection {
        self.connection.as_mut().expect("open writer")
    }
}
impl Driver for SqliteDriver {
    async fn info(&mut self) -> Result<Value> {
        let version: String = sqlx::query_scalar("SELECT sqlite_version()")
            .fetch_one(&mut *self.connection())
            .await?;
        let compile_options: Vec<String> = sqlx::query_scalar("PRAGMA compile_options")
            .fetch_all(&mut *self.connection())
            .await?;
        let foreign_keys: i64 = sqlx::query_scalar("PRAGMA foreign_keys")
            .fetch_one(&mut *self.connection())
            .await?;
        let journal_mode: String = sqlx::query_scalar("PRAGMA journal_mode")
            .fetch_one(&mut *self.connection())
            .await?;
        let schema_version: Option<i64> =
            sqlx::query_scalar("SELECT MAX(version) FROM _sqlx_migrations")
                .fetch_one(&mut *self.connection())
                .await?;
        let synchronous: i64 = sqlx::query_scalar("PRAGMA synchronous")
            .fetch_one(self.connection())
            .await?;
        let busy_timeout: i64 = sqlx::query_scalar("PRAGMA busy_timeout")
            .fetch_one(self.connection())
            .await?;
        Ok(
            json!({"sqlite_version":version,"compile_options":compile_options,"foreign_keys":foreign_keys,
            "journal_mode":journal_mode,"synchronous":synchronous,"busy_timeout_ms":busy_timeout,"observed_connection":"writer","schema_version":schema_version,"minimum_reader":schema_version}),
        )
    }

    async fn begin(&mut self) -> Result<()> {
        sqlx::query("BEGIN IMMEDIATE")
            .execute(self.connection())
            .await?;
        Ok(())
    }
    async fn apply(&mut self, action: &Mutation) -> Result<Value> {
        let label = match action {
            Mutation::ParticipationQq(receivers, groups) => {
                sqlx::query("DELETE FROM participation_qq_receivers")
                    .execute(self.connection())
                    .await?;
                sqlx::query("DELETE FROM participation_qq_groups")
                    .execute(self.connection())
                    .await?;
                for stage in receivers {
                    sqlx::query("INSERT INTO participation_qq_receivers VALUES(?)")
                        .bind(stage)
                        .execute(self.connection())
                        .await?;
                }
                for (namespace, group, stage, enabled) in groups {
                    sqlx::query("INSERT INTO participation_qq_groups VALUES(?,?,?,?)")
                        .bind(namespace)
                        .bind(group)
                        .bind(stage)
                        .bind(enabled)
                        .execute(self.connection())
                        .await?;
                }
                return Ok(Value::Null);
            }
            Mutation::QqConnections(stages) => {
                sqlx::query("DELETE FROM qq_connections")
                    .execute(self.connection())
                    .await?;
                for stage in stages {
                    sqlx::query("INSERT INTO qq_connections(stage) VALUES(?)")
                        .bind(stage)
                        .execute(self.connection())
                        .await?;
                }
                return Ok(Value::Null);
            }
            Mutation::ToolBudget(exec, actor, op, read) => {
                return crate::tools::budget::charge(self.connection(), exec, actor, op, *read)
                    .await;
            }
            Mutation::SeedPausedGroup(namespace, group, stage) => {
                sqlx::query("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision,paused) VALUES(?,?,?,0,1,1)
                    ON CONFLICT(namespace,native_group) DO UPDATE SET paused=1 WHERE NOT enabled AND revision=1")
                    .bind(namespace).bind(group).bind(stage).execute(self.connection()).await?;
                return Ok(Value::Null);
            }
            Mutation::ProfileConfig(service, request) => {
                return crate::model::profile_store::apply(self.connection(), service, request)
                    .await;
            }
            Mutation::Control(service, request) => {
                return crate::operator::domain::apply(self.connection(), service, request).await;
            }
            Mutation::Personal(change) => {
                return crate::host::personal::apply(self.connection(), change).await;
            }
            Mutation::Host(change) => {
                return crate::host::domain::apply(self.connection(), change).await;
            }
            Mutation::Vector(change) => {
                if matches!(**change, crate::memory::embedding::Change::OpenReference(_)) {
                    self.has_reference_index = true;
                }

                return crate::memory::embedding::apply(self.connection(), change).await;
            }
            Mutation::Extraction(change) => {
                return crate::memory::extract::apply(self.connection(), change).await;
            }
            Mutation::Memory(change) => {
                return crate::memory::apply(self.connection(), change).await;
            }
            Mutation::Command(change) => {
                return crate::commands::apply(self.connection(), change).await;
            }
            Mutation::Media(change) => return crate::media::apply(self.connection(), change).await,
            Mutation::WorkSignal(action) => {
                return crate::work::signal::apply(self.connection(), action).await;
            }
            Mutation::Work(call) => return crate::work::apply(self.connection(), call).await,
            Mutation::Delegation(change) => {
                return crate::work::delegation::apply(self.connection(), change).await;
            }
            Mutation::Tool(change) => return crate::tools::apply(self.connection(), change).await,
            Mutation::History(change) => {
                return crate::history::apply(self.connection(), change).await;
            }
            Mutation::Social(change) => {
                return crate::social::apply(self.connection(), change).await;
            }
            Mutation::Main(cfg, change) => {
                return crate::runtime::main::apply(self.connection(), cfg, change).await;
            }
            Mutation::RecoverGroup(request) => {
                return crate::ingress::group_recovery::apply(self.connection(), request).await;
            }
            Mutation::TakeContacts(online, asked) => {
                return crate::ingress::takeover::contact(self.connection(), online, asked).await;
            }
            Mutation::TakeGroup(request) => {
                return crate::ingress::takeover::group(self.connection(), request).await;
            }
            Mutation::LimitSwitch(request) => {
                return crate::ingress::limits::switch(self.connection(), request).await;
            }
            Mutation::DisableGroup(request) => {
                return crate::ingress::group_recovery::disable(self.connection(), request).await;
            }
            Mutation::Person(change) => {
                return crate::identity::person::apply(self.connection(), change).await;
            }
            Mutation::Assignment(action) => {
                return crate::identity::assignment::apply(self.connection(), action).await;
            }
            Mutation::Entry(action) => {
                return crate::identity::entry::apply(self.connection(), action).await;
            }
            Mutation::Ingress(request) => {
                return crate::ingress::admit::apply(self.connection(), request)
                    .await
                    .map(|(receipt, _)| receipt);
            }
            Mutation::RenameGroup(group, name) => {
                crate::ingress::space_name::rename(self.connection(), group, name).await?;
                return Ok(Value::Null);
            }
            Mutation::Claim(event) => {
                return crate::ingress::admit::claim(self.connection(), *event).await;
            }
            Mutation::ObserveQqAccount(namespace, native) => {
                let native = crate::identity::native("qq", native);
                let conn = self.connection();
                let id = crate::identity::new_id(conn).await?;
                sqlx::query(
                    "INSERT INTO accounts(id,platform,namespace,native) VALUES(?,'qq',?,?)
                    ON CONFLICT(platform,namespace,native) DO NOTHING",
                )
                .bind(id)
                .bind(namespace)
                .bind(native)
                .execute(&mut *conn)
                .await?;
                let original: String = sqlx::query_scalar(
                    "SELECT id FROM accounts WHERE platform='qq' AND namespace=? AND native=?",
                )
                .bind(namespace)
                .bind(native)
                .fetch_one(conn)
                .await?;
                return Ok(json!(original));
            }
            Mutation::Effect(action) => {
                return crate::runtime::effects::apply(self.connection(), action).await;
            }
            Mutation::Privacy(action) => {
                return crate::privacy::apply(self.connection(), action).await;
            }
            Mutation::SecretsRemoved { ids, checked } => {
                sqlx::query(
                    "DELETE FROM secret_removals WHERE id IN(SELECT value FROM json_each(?1))
                     AND NOT EXISTS(SELECT 1 FROM command_secret_places
                      WHERE used AND path NOT IN(SELECT value FROM json_each(?2)))",
                )
                .bind(serde_json::to_string(ids)?)
                .bind(serde_json::to_string(checked)?)
                .execute(self.connection())
                .await?;
                return Ok(Value::Null);
            }
            Mutation::SecretPlace {
                place,
                spelling,
                used,
            } => {
                crate::privacy::secrets::list(self.connection(), place, spelling, *used).await?;
                return Ok(Value::Null);
            }
            Mutation::SecretPlaceSettled {
                place,
                used,
                people,
                names,
            } => {
                sqlx::query(
                    "DELETE FROM pending_secret_erasures WHERE place=?1
                     AND person IN(SELECT value FROM json_each(?2))
                     AND (SELECT used FROM command_secret_places WHERE path=?1)<=?3",
                )
                .bind(place)
                .bind(serde_json::to_string(people)?)
                .bind(used)
                .execute(self.connection())
                .await?;
                sqlx::query(
                    "DELETE FROM pending_secret_deletes WHERE place=? AND (person,name) IN(
                     SELECT value->>0,value->>1 FROM json_each(?))",
                )
                .bind(place)
                .bind(serde_json::to_string(names)?)
                .execute(self.connection())
                .await?;
                return Ok(Value::Null);
            }
            Mutation::SecretPlaceGone(path) => {
                // Its spellings and what was open there go with it.
                sqlx::query("DELETE FROM command_secret_places WHERE path=?")
                    .bind(path)
                    .execute(self.connection())
                    .await?;
                return Ok(Value::Null);
            }
            Mutation::Search(c) => return crate::model::search::apply(self.connection(), c).await,
            Mutation::Drawing(change) => {
                return crate::model::drawing::apply(self.connection(), change).await;
            }
            Mutation::Model(action) => {
                return crate::model::attempt::apply(self.connection(), action).await;
            }
            Mutation::TraceRetention(days) => {
                return crate::operator::domain::trace::retain(self.connection(), *days).await;
            }
            Mutation::SetLabel(value) => value.as_str(),
            #[cfg(test)]
            Mutation::Invalid => "must rollback",
        };
        sqlx::query("SAVEPOINT apply_metadata")
            .execute(self.connection())
            .await?;
        let row = sqlx::query(
            "INSERT INTO core_meta(key,value,revision) VALUES('label',?,1) \
            ON CONFLICT(key) DO UPDATE SET value=excluded.value,revision=core_meta.revision+1 \
            RETURNING value,revision",
        )
        .bind(label)
        .fetch_one(self.connection())
        .await?;
        sqlx::query("RELEASE SAVEPOINT apply_metadata")
            .execute(self.connection())
            .await?;
        #[cfg(test)]
        if matches!(action, Mutation::Invalid) {
            sqlx::query("INSERT INTO deliberately_missing_table VALUES(1)")
                .execute(self.connection())
                .await?;
        }
        Ok(
            json!({"value": row.try_get::<String,_>("value")?, "revision": row.try_get::<i64,_>("revision")?}),
        )
    }
    async fn commit(&mut self) -> Result<()> {
        if self.has_reference_index {
            crate::memory::index::sync(self.connection()).await?;
        }
        #[cfg(test)]
        tests::commit_barrier("before").await;
        sqlx::query("COMMIT").execute(self.connection()).await?;
        #[cfg(test)]
        tests::commit_barrier("after").await;
        Ok(())
    }
    async fn rollback(&mut self) -> Result<()> {
        sqlx::query("ROLLBACK").execute(self.connection()).await?;
        Ok(())
    }
    async fn close(&mut self) -> Result<()> {
        if self.close_uncertain {
            return Err("physical close remains unknown".into());
        }
        if let Some(connection) = self.connection.take() {
            self.close_uncertain = true;
            connection.close().await?;
            self.close_uncertain = false;
        }
        Ok(())
    }
    async fn reopen(&mut self) -> Result<()> {
        if self.close_uncertain {
            return Err("cannot reopen after unknown physical close".into());
        }
        *self = Self::open(&self.data).await?;
        Ok(())
    }
}

struct Signals {
    accepting: AtomicBool,
    active: AtomicBool,
    commits: AtomicU64,
    hints: broadcast::Sender<u64>,
}

enum Command {
    Inspect(oneshot::Sender<Result<Value>>),
    /// With the turn it is written for, whose settings the writer then reads.
    Write(
        Box<Mutation>,
        crate::settings::stored::Scope,
        oneshot::Sender<Result<Value>>,
    ),
    Shutdown(oneshot::Sender<Result<()>>),
}

#[derive(Clone)]
pub struct Store {
    pub(crate) draining_http: tokio::sync::watch::Sender<bool>,
    pub(crate) active_turns: crate::runtime::main::activity::Active,
    pub(crate) reflection_budget: Option<crate::host::maintenance::ReflectionBudget>,
    pub(crate) audio_preparation: crate::runtime::main::audio::Places,
    pub(crate) profile_files: Option<Arc<crate::model::profile_store::Service>>,
    pub(crate) control: Option<Arc<crate::operator::domain::Service>>,
    pub media: Option<Arc<crate::media::Runtime>>,
    pub host: Option<Arc<crate::host::Hub>>,
    pub vectors: Option<Arc<crate::memory::embedding::Engine>>,
    pub search: Option<Arc<crate::model::search::Engine>>,
    pub main: Option<Arc<crate::runtime::main::Config>>,
    /// The people's command credentials: a file the `yuki` command and the sandbox Manager write.
    pub(crate) command_secrets: Option<Arc<Path>>,
    /// The data directory.
    pub(crate) data: Option<Arc<Path>>,
    commands: mpsc::Sender<Command>,
    readers: SqlitePool,
    // A long pair of authorized reports can occupy both ordinary readers.
    // Public readiness has its own read-only connection to the same WAL.
    probes: SqlitePool,
    signals: Arc<Signals>,
}

#[derive(Serialize)]
pub struct Health {
    pub reader_ok: bool,
    pub writer_accepting: bool,
    pub commits: u64,
}

impl Store {
    pub fn subscribe_commits(&self) -> broadcast::Receiver<u64> {
        self.signals.hints.subscribe()
    }
    pub async fn open(owner: &crate::config::Owner) -> Result<Self> {
        let data = &owner.data;
        if !data.join("core.sqlite").is_file() {
            return Err("database missing; use init/migrate".into());
        }
        bootstrap(data).await?;
        let mut driver = SqliteDriver::open(data).await?;
        let ready = async {
            schema::verify(driver.connection()).await?;
            crate::upgrade::settle_first(driver.connection()).await?;
            crate::model::attempt::recover_unanswered(driver.connection()).await?;
            crate::model::drawing::recover(driver.connection()).await?;
            crate::social::send::recover(driver.connection()).await?;
            crate::work::management::recover(driver.connection()).await?;
            crate::work::delegation::recover(driver.connection()).await?;
            crate::privacy::forget::finish_earlier(driver.connection()).await?;
            read_pool(data).await
        }
        .await;
        match ready {
            Ok(readers) => Ok(Self::start(driver, readers, owner)),
            Err(error) => {
                driver.close().await?;
                Err(error)
            }
        }
    }
    fn start(mut driver: impl Driver, readers: SqlitePool, owner: &crate::config::Owner) -> Self {
        let (commands, mut queue) = mpsc::channel(64);
        let signals = Arc::new(Signals {
            accepting: AtomicBool::new(true),
            active: AtomicBool::new(false),
            commits: AtomicU64::new(0),
            hints: broadcast::channel(16).0,
        });
        let state = signals.clone();
        // The caller may disappear during startup or shutdown. The writer owns the
        // lock until its current transaction and every checked-out reader have closed.
        let owner = owner.clone();
        let pool = readers.clone();
        let probes = SqlitePoolOptions::new()
            .max_connections(1)
            .connect_lazy_with(options(&owner.data).read_only(true));
        let probe_pool = probes.clone();
        tokio::spawn(async move {
            let mut shutdown = None;
            while let Some(command) = queue.recv().await {
                match command {
                    Command::Inspect(reply) => {
                        if !reply.is_closed() {
                            let _ = reply.send(driver.info().await);
                        }
                    }
                    Command::Shutdown(reply) => {
                        shutdown = Some(reply);
                        break;
                    }
                    Command::Write(action, scope, reply) => {
                        if reply.is_closed() {
                            continue;
                        }
                        if !state.accepting.load(Ordering::SeqCst) {
                            let _ = reply.send(Err("writer unavailable".into()));
                            continue;
                        }
                        state.active.store(true, Ordering::SeqCst);
                        let mut committing = false;
                        let mut result: Result<Value> = async {
                            driver.begin().await?;
                            let value =
                                crate::settings::stored::within(scope, driver.apply(&action))
                                    .await?;
                            if reply.is_closed() {
                                return Err("caller canceled before commit".into());
                            }
                            committing = true;
                            driver.commit().await?;
                            Ok(value)
                        }
                        .await;
                        if result.is_err() && driver.rollback().await.is_err() {
                            state.accepting.store(false, Ordering::SeqCst);
                            let closed = driver.close().await.is_ok();
                            if closed && driver.reopen().await.is_ok() {
                                state.accepting.store(true, Ordering::SeqCst);
                            }
                            // Closing ends an unfinished transaction. It does not answer for a
                            // COMMIT whose reply was lost, and an unknown close answers nothing.
                            if committing || !closed {
                                result = result.map_err(|error| {
                                    format!("{error}; database outcome unknown").into()
                                });
                            }
                        }
                        crate::commands::secrets::admitted(result.is_ok());
                        state.active.store(false, Ordering::SeqCst);
                        if result.is_ok() {
                            let revision = state.commits.fetch_add(1, Ordering::SeqCst) + 1;
                            let _ = state.hints.send(revision);
                        }
                        let _ = reply.send(result);
                    }
                }
            }
            state.accepting.store(false, Ordering::SeqCst);
            drop(queue);
            let outcome = driver.close().await;
            pool.close().await;
            probe_pool.close().await;
            drop(owner);
            if let Some(reply) = shutdown {
                let _ = reply.send(outcome);
            }
        });
        Self {
            draining_http: tokio::sync::watch::channel(false).0,
            active_turns: Default::default(),
            reflection_budget: None,
            audio_preparation: crate::runtime::main::audio::Places::new(
                crate::settings::get().audio.concurrency,
                crate::settings::get().audio.pending,
            ),
            profile_files: None,
            control: None,
            vectors: None,
            media: None,
            search: None,
            main: None,
            command_secrets: None,
            data: None,
            host: None,
            commands,
            readers,
            probes,
            signals,
        }
    }
    pub async fn write(&self, action: Mutation) -> Result<Value> {
        if !self.signals.accepting.load(Ordering::SeqCst) {
            return Err("writer unavailable".into());
        }
        let (reply, result) = oneshot::channel();
        self.commands
            .send(Command::Write(
                Box::new(action),
                crate::settings::stored::here(),
                reply,
            ))
            .await
            .map_err(|_| "writer stopped")?;
        result.await.map_err(|_| "writer stopped before response")?
    }
    pub(crate) fn readers(&self) -> &SqlitePool {
        &self.readers
    }

    pub async fn label(&self) -> Result<Value> {
        let row = sqlx::query("SELECT value,revision FROM core_meta WHERE key='label'")
            .fetch_optional(&self.readers)
            .await?;
        Ok(match row {
            Some(row) => json!({"value": row.try_get::<String,_>("value")?,
            "revision": row.try_get::<i64,_>("revision")?}),
            None => Value::Null,
        })
    }
    pub(crate) fn probes(&self) -> &SqlitePool {
        &self.probes
    }
    pub async fn health(&self) -> Health {
        Health {
            reader_ok: sqlx::query("SELECT 1")
                .fetch_one(&self.probes)
                .await
                .is_ok(),
            writer_accepting: self.signals.accepting.load(Ordering::SeqCst),
            commits: self.signals.commits.load(Ordering::SeqCst),
        }
    }
    pub async fn database_info(&self) -> Result<Value> {
        let (reply, result) = oneshot::channel();
        self.commands
            .send(Command::Inspect(reply))
            .await
            .map_err(|_| "writer stopped")?;
        result.await?
    }
    pub async fn shutdown(&self) -> Result<()> {
        self.signals.accepting.store(false, Ordering::SeqCst);
        let (reply, result) = oneshot::channel();
        self.commands
            .send(Command::Shutdown(reply))
            .await
            .map_err(|_| "writer stopped")?;
        result.await.map_err(|_| "writer close not acknowledged")?
    }
}

#[cfg(test)]
pub(crate) mod tests;
