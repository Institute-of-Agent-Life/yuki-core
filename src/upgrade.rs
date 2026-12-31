//! Take over the deployment directory of a Python Yuki 4.2.x, in place and once. `yuki setup
//! platforms-migrate` runs this before the new containers start, and deploy/start.sh runs it again
//! before the Host: whichever finds the Python Bot stopped does the work.
//!
//! The Python database, the model file, the persona and .env are read and never written, so the
//! previous image still runs until then. The Host's own `core.sqlite` with the people, accounts,
//! groups, chats, memories and schedules (`live`) and `handoff.sqlite` with the states of old work
//! are both made and checked in a private directory, then moved into place, then the receipt is
//! written. Only what cannot be carried is refused by name, until the operator accepts in .env that
//! it stays history.
//!
//! A finished takeover is not repeated: from then on this store is the newer one. The same Python
//! database is left alone, a changed one is refused with the two ways out.
mod live;
pub(crate) use live::import;

use crate::{
    Result, config::Owner, handoff, media::blob::Root, model::profile_store::deployment, store,
};
use serde_json::{Value, json};
use sqlx::{Connection, SqliteConnection, sqlite::SqliteConnectOptions};
use std::{
    collections::{BTreeMap, BTreeSet},
    env,
    fs::{self, File, OpenOptions},
    io::{self, Read},
    path::{Path, PathBuf},
    time::UNIX_EPOCH,
};

const SOURCE: &str = "yuki.db";
const RECEIPT: &str = ".python-upgrade.json";
const WORK: &str = ".python-upgrade";
/// An unfinished upgrade: its id, and the stage it reached. `reading` made nothing outside `WORK`.
/// `placing` has both stores whole and is moving them, and carries the receipt that ends it.
const BEGUN: &str = ".python-upgrade.begun";
/// The same id inside `WORK`. A directory without it is somebody else's and is never removed.
const MARKER: &str = "operation";
/// Where the converted model file goes, below the deployment root. start.sh names the same place.
const MODELS: &str = "webui-config/yuki-core";
const MODEL_FILE: &str = "model_profiles.toml";
const CORE: &str = "core.sqlite";
const HISTORY: &str = "handoff.sqlite";
const ACCEPT: &str = "YUKI_UPGRADE_HISTORY_ONLY";
/// What an operator would miss first. Without a row in any of these there is nothing to lose.
const MISSED: [&str; 4] = ["persons", "spaces", "chat_events", "memory_facts"];
const START_OVER: &str = "to start over from the Python database, move data/core.sqlite with any -wal and -shm file, data/handoff.sqlite and data/.python-upgrade.json away together; \
     what this version wrote since is then left behind, and whoever was forgotten in it has to be forgotten again";

#[derive(clap::Args)]
pub struct Options {
    /// The directory that holds .env, data/, character/ and webui-config/.
    #[arg(long)]
    deployment_root: PathBuf,
}

/// A deployment setting: a relative path starts at the deployment root, as Compose mounts it.
fn setting(root: &Path, name: &str, fallback: &str) -> PathBuf {
    let value = env::var(name).unwrap_or_default();
    root.join(match value.trim() {
        "" => fallback,
        value => value,
    })
}

fn sidecar(database: &Path, suffix: &str) -> PathBuf {
    let mut path = database.as_os_str().to_owned();
    path.push(suffix);
    path.into()
}

/// The size and time of the database and its WAL; null when there is no database.
fn state(source: &Path) -> Result<Value> {
    let mut files = Vec::new();
    for path in [source.to_owned(), sidecar(source, "-wal")] {
        files.push(match fs::symlink_metadata(&path) {
            Ok(meta) if meta.is_file() => {
                let modified = meta.modified()?.duration_since(UNIX_EPOCH)?.as_nanos();
                json!({"bytes":meta.len(),"modified":modified.to_string()})
            }
            Ok(_) => return Err(crate::refused("data/yuki.db is not a regular file")),
            Err(error) if error.kind() == io::ErrorKind::NotFound => Value::Null,
            Err(error) => return Err(error.into()),
        });
    }
    Ok(if files[0].is_null() {
        Value::Null
    } else {
        Value::Array(files)
    })
}

fn receipt(data: &Path) -> Result<Option<Value>> {
    match fs::read(data.join(RECEIPT)) {
        Ok(bytes) => {
            Ok(Some(serde_json::from_slice(&bytes).map_err(|_| {
                crate::refused("data/.python-upgrade.json is damaged")
            })?))
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error.into()),
    }
}

/// The name of the character an upgrade took over. It outranks the installer's.
pub fn character(data: &Path) -> Result<Option<String>> {
    Ok(receipt(data)?.and_then(|receipt| receipt["character"].as_str().map(str::to_owned)))
}

/// Whether the Python Bot of this directory runs. When it does not, the lock it would need is held
/// for as long as the file is.
enum Python {
    Runs,
    Stopped(Option<File>),
}

/// The file is there once a Bot has started. Without it the database itself is locked, so that a
/// refusal writes nothing.
fn python(source: &Path) -> Result<Python> {
    let path = sidecar(source, ".application.lock");
    let file = match fs::symlink_metadata(&path) {
        Ok(meta) if meta.is_file() => File::open(path)?,
        Ok(_) => {
            return Err(crate::refused(
                "data/yuki.db.application.lock is not a regular file",
            ));
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => match File::open(source) {
            Ok(file) => file,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return Ok(Python::Stopped(None));
            }
            Err(error) => return Err(error.into()),
        },
        Err(error) => return Err(error.into()),
    };
    match file.try_lock() {
        Ok(()) => Ok(Python::Stopped(Some(file))),
        Err(fs::TryLockError::WouldBlock) => Ok(Python::Runs),
        Err(fs::TryLockError::Error(error)) => Err(error.into()),
    }
}

/// What a Host asks before it owns a data directory. It holds the Python Bot's lock from here on, so
/// the previous image cannot start beside it, and it does not run on half an upgrade or beside a
/// database that has gone on without it.
pub(crate) fn host_guard(data: &Path) -> Result<Option<File>> {
    let source = data.join(SOURCE);
    let receipt = receipt(data)?;
    if receipt.is_none() && Operation::unfinished(data)?.is_some() {
        return Err(crate::refused(
            "the upgrade of this directory is not finished; run `yuki-core upgrade` again",
        ));
    }
    if state(&source)?.is_null() {
        return Ok(None);
    }
    let lock = sidecar(&source, ".application.lock");
    if fs::symlink_metadata(&lock).is_err_and(|error| error.kind() == io::ErrorKind::NotFound) {
        // The previous image looks for this file only.
        OpenOptions::new().append(true).create(true).open(&lock)?;
    }
    let Python::Stopped(held) = python(&source)? else {
        return Err(crate::refused(
            "the Python Bot of this directory still runs; stop it first",
        ));
    };
    let now = state(&source)?;
    if receipt.is_some_and(|receipt| receipt["source"] != now) {
        return Err(crate::refused(
            "data/yuki.db is not as the upgrade left it; run `yuki-core upgrade` to have it compared",
        ));
    }
    Ok(held)
}

/// One upgrade, from before its first file to after its receipt.
struct Operation {
    data: PathBuf,
    id: String,
    /// The receipt, once both stores are whole.
    placing: Option<Value>,
}
impl Operation {
    fn unfinished(data: &Path) -> Result<Option<Self>> {
        let bytes = match fs::read(data.join(BEGUN)) {
            Ok(bytes) => bytes,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(error.into()),
        };
        let mut note: Value = serde_json::from_slice(&bytes).unwrap_or_default();
        let id = note["operation"]
            .as_str()
            .filter(|id| !id.is_empty())
            .ok_or_else(|| crate::refused("data/.python-upgrade.begun is damaged"))?
            .to_owned();
        let placing = (note["stage"] == "placing").then(|| note["receipt"].take());
        Ok(Some(Self {
            data: data.to_owned(),
            id,
            placing,
        }))
    }
    /// Go on with the unfinished one, or write down a new one before it makes anything.
    fn begin(data: &Path) -> Result<Self> {
        if let Some(unfinished) = Self::unfinished(data)? {
            return Ok(unfinished);
        }
        let begun = Self {
            data: data.to_owned(),
            id: crate::host::personal::credentials::random::<24>()?,
            placing: None,
        };
        begun.note()?;
        Ok(begun)
    }
    fn note(&self) -> Result<()> {
        let mut note = json!({"operation":self.id,"stage":"reading"});
        if let Some(receipt) = &self.placing {
            note["stage"] = json!("placing");
            note["receipt"] = receipt.clone();
        }
        publish(&self.data, &[(BEGUN, note.to_string().as_bytes())])
    }
    fn work(&self) -> PathBuf {
        self.data.join(WORK)
    }
    /// Remove what an earlier run left. A directory without this operation's id stays, whatever it
    /// holds; an empty one holds nothing to lose.
    fn clean(&self) -> Result<()> {
        let directory = self.work();
        let foreign = || crate::refused("data/.python-upgrade is not this upgrade's; move it away");
        match fs::symlink_metadata(&directory) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
            Err(error) => return Err(error.into()),
            Ok(meta) if meta.is_dir() => {}
            Ok(_) => return Err(foreign()),
        }
        if self.owns() {
            // The marker goes last, so that an interrupted removal can still be finished.
            for item in fs::read_dir(&directory)? {
                let item = item?;
                if item.file_name() == MARKER {
                    continue;
                }
                if item.file_type()?.is_dir() {
                    fs::remove_dir_all(item.path())?;
                } else {
                    fs::remove_file(item.path())?;
                }
            }
            fs::remove_file(directory.join(MARKER))?;
        }
        fs::remove_dir(&directory).map_err(|_| foreign())
    }
    fn owns(&self) -> bool {
        fs::read(self.work().join(MARKER)).is_ok_and(|id| id == self.id.as_bytes())
    }
    fn finish(self) -> Result<()> {
        Root::open(&self.data)?.unlink(BEGUN)
    }
    /// An end that made nothing.
    fn abandon(self) -> Result<()> {
        if self.owns() {
            self.clean()?;
        }
        self.finish()
    }

    /// Move both stores to where the Host looks for them and end with the receipt. A run that was
    /// killed in here is finished by the next one, from what still has to be moved.
    fn place(self) -> Result<()> {
        let receipt = self.placing.as_ref().ok_or("nothing to place")?;
        for name in [HISTORY, CORE] {
            let (made, place) = (self.work().join(name), self.data.join(name));
            match (made.try_exists()?, place.try_exists()?) {
                (true, false) => fs::rename(&made, &place)?,
                (false, true) => {}
                (true, true) => {
                    return Err(crate::refused(format!(
                        "data/{name} is in the way of the upgrade's own; move it away and run this again"
                    )));
                }
                (false, false) => {
                    return Err(crate::refused(format!(
                        "data/{name}, which an interrupted upgrade had made, is missing; put it back, or, to start over, \
                         move data/{CORE}, data/{HISTORY} and data/{BEGUN} away"
                    )));
                }
            }
        }
        #[cfg(unix)]
        File::open(&self.data)?.sync_all()?;
        let bytes = serde_json::to_vec(receipt)?;
        publish(&self.data, &[(RECEIPT, bytes.as_slice())])?;
        self.clean()?;
        self.finish()
    }
}

/// Commits a killed Python Bot left in the WAL and nowhere else, as its shared memory counts them. That
/// file is gone after an orderly stop, and then there are none.
fn uncommitted(source: &Path) -> Result<i64> {
    let mut header = [0u8; 100];
    match File::open(sidecar(source, "-shm")) {
        Ok(mut file) => {
            if file.read_exact(&mut header).is_err() {
                return Ok(0);
            }
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(0),
        Err(error) => return Err(error.into()),
    }
    // Two copies of the index header, then how many frames the database already has.
    if header[..48] != header[48..96] || header[12] == 0 {
        return Ok(0);
    }
    let number = |at: usize| {
        u32::from_ne_bytes([header[at], header[at + 1], header[at + 2], header[at + 3]])
    };
    let (frames, moved) = (number(16), number(96));
    Ok(if frames > moved { frames.into() } else { 0 })
}

/// Copy the database into the operation's own directory, bring the WAL into the copy and check the
/// whole of it. The copy holds every message, so it never outlives the run.
async fn snapshot(operation: &Operation, source: &Path) -> Result<PathBuf> {
    if sidecar(source, "-journal").try_exists()? {
        return Err(crate::refused(
            "data/yuki.db has an unfinished transaction (yuki.db-journal); start and stop the previous image once",
        ));
    }
    let expected = uncommitted(source)?;
    operation.clean()?;
    let directory = operation.work();
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.create(&directory)?;
    fs::write(directory.join(MARKER), &operation.id)?;
    let copy = directory.join("source.sqlite");
    for suffix in ["", "-wal"] {
        let from = sidecar(source, suffix);
        if from.try_exists()? {
            fs::copy(from, sidecar(&copy, suffix))?;
        }
    }
    let options = SqliteConnectOptions::new()
        .filename(&copy)
        .pragma("trusted_schema", "OFF");
    let mut db = SqliteConnection::connect_with(&options)
        .await
        .map_err(|_| crate::refused("data/yuki.db cannot be read"))?;
    let result = settle(&mut db, expected).await;
    db.close().await?;
    result?;
    Ok(copy)
}

async fn settle(db: &mut SqliteConnection, expected: i64) -> Result<()> {
    let unread = |_| crate::refused("data/yuki.db cannot be read");
    let (_, frames, _): (i64, i64, i64) = sqlx::query_as("PRAGMA wal_checkpoint(PASSIVE)")
        .fetch_one(&mut *db)
        .await
        .map_err(unread)?;
    // Minus one is a database that keeps no WAL.
    if frames.max(0) < expected {
        return Err(crate::refused(
            "data/yuki.db-wal, which holds the last messages of the previous image, is missing or damaged; \
             put it back beside data/yuki.db, or start and stop the previous image once",
        ));
    }
    let (busy, _, _): (i64, i64, i64) = sqlx::query_as("PRAGMA wal_checkpoint(TRUNCATE)")
        .fetch_one(&mut *db)
        .await
        .map_err(unread)?;
    let mode: String = sqlx::query_scalar("PRAGMA journal_mode=DELETE")
        .fetch_one(&mut *db)
        .await
        .map_err(unread)?;
    let integrity: Vec<String> = sqlx::query_scalar("PRAGMA integrity_check")
        .fetch_all(&mut *db)
        .await
        .map_err(unread)?;
    if busy != 0 || mode != "delete" || integrity != ["ok"] {
        return Err(crate::refused("data/yuki.db fails its integrity check"));
    }
    let broken: Vec<(String, i64)> = sqlx::query_as(
        "SELECT \"table\",count(*) FROM pragma_foreign_key_check GROUP BY 1 ORDER BY 1",
    )
    .fetch_all(&mut *db)
    .await
    .map_err(unread)?;
    let broken: Vec<_> = broken
        .iter()
        .filter(|(table, _)| live::reads(table))
        .map(|(table, count)| format!("{table} {count}"))
        .collect();
    if !broken.is_empty() {
        return Err(crate::refused(format!(
            "data/yuki.db has rows that name others which are not there: {}",
            broken.join(", ")
        )));
    }
    Ok(())
}

/// What the Python database holds.
pub(crate) struct Contents {
    revision: String,
    /// The newest message there ever was, not the newest there is: a forget may have removed that one.
    last_event: i64,
    /// The highest number each table has given out.
    marks: BTreeMap<String, i64>,
    character: Option<String>,
    /// Every table with rows, but for the indexes of virtual tables.
    rows: BTreeMap<String, i64>,
}

async fn contents(path: &Path) -> Result<Contents> {
    let options = SqliteConnectOptions::new()
        .filename(path)
        .read_only(true)
        .busy_timeout(std::time::Duration::from_secs(5))
        .pragma("trusted_schema", "OFF");
    let mut db = SqliteConnection::connect_with(&options).await?;
    let result = read(&mut db).await;
    db.close().await?;
    result
}

async fn read(db: &mut SqliteConnection) -> Result<Contents> {
    let tables: Vec<(String, String)> = sqlx::query_as(
        "SELECT name,coalesce(sql,'') FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name",
    )
    .fetch_all(&mut *db)
    .await?;
    let present: BTreeSet<&str> = tables.iter().map(|(name, _)| name.as_str()).collect();
    if !present.contains("alembic_version") || !present.contains("chat_events") {
        return Err(crate::refused("data/yuki.db is not a Python Yuki database"));
    }
    let is_virtual = |sql: &str| sql.to_ascii_uppercase().starts_with("CREATE VIRTUAL TABLE");
    let indexes: Vec<String> = tables
        .iter()
        .filter(|(_, sql)| is_virtual(sql))
        .map(|(name, _)| format!("{name}_"))
        .collect();
    let mut rows = BTreeMap::new();
    for (name, sql) in &tables {
        if name == "alembic_version"
            || is_virtual(sql)
            || indexes.iter().any(|index| name.starts_with(index))
        {
            continue;
        }
        let count: i64 = sqlx::query_scalar(&format!(
            "SELECT count(*) FROM \"{}\"",
            name.replace('"', "\"\"")
        ))
        .fetch_one(&mut *db)
        .await?;
        if count > 0 {
            rows.insert(name.clone(), count);
        }
    }
    let revisions: Vec<String> = sqlx::query_scalar("SELECT version_num FROM alembic_version")
        .fetch_all(&mut *db)
        .await?;
    let character = if present.contains("character_profile") {
        sqlx::query_scalar("SELECT display_name FROM character_profile LIMIT 1")
            .fetch_optional(&mut *db)
            .await?
    } else {
        None
    };
    let numbered: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence')",
    )
    .fetch_one(&mut *db)
    .await?;
    let marks: BTreeMap<String, i64> = if numbered {
        sqlx::query_as::<_, (String, i64)>("SELECT name,coalesce(seq,0) FROM sqlite_sequence")
            .fetch_all(&mut *db)
            .await?
            .into_iter()
            .collect()
    } else {
        BTreeMap::new()
    };
    let newest: i64 = sqlx::query_scalar("SELECT coalesce(max(id),0) FROM chat_events")
        .fetch_one(&mut *db)
        .await?;
    Ok(Contents {
        revision: revisions.join(","),
        last_event: newest.max(marks.get("chat_events").copied().unwrap_or(0)),
        marks,
        character,
        rows,
    })
}

fn list(rows: &BTreeMap<String, i64>, only: impl Fn(&str) -> bool) -> String {
    rows.iter()
        .filter(|(name, _)| only(name))
        .map(|(name, count)| format!("{name} {count}"))
        .collect::<Vec<_>>()
        .join(", ")
}

/// Everything that stands in the way, so that one run names it all. `missing` is what the live import
/// would need and this database does not have.
fn refusals(found: &Contents, missing: &[String], accepted: bool) -> Vec<String> {
    let mut refused = Vec::new();
    if !handoff::supported(&found.revision) {
        refused.push(format!(
            "data/yuki.db has schema revision {}, which this version cannot read; upgrade to Python Yuki 4.2.1 first",
            found.revision
        ));
    }
    if !missing.is_empty()
        && !accepted
        && MISSED.iter().any(|table| found.rows.contains_key(*table))
    {
        refused.push(format!(
            "this version does not take over what Yuki knows. It would start without people, administrators, paired devices, conversations and memories. \
             Kept in data/handoff.sqlite as history the Host does not use: {}. Left in data/yuki.db only: {}. \
             To start like that, put {ACCEPT}=yes into .env and run this again; data/yuki.db stays either way",
            list(&found.rows, handoff::reads),
            list(&found.rows, |name| !handoff::reads(name)),
        ));
    }
    refused
}

fn refusal(refused: &[String]) -> Box<dyn std::error::Error + Send + Sync> {
    crate::refused(format!(
        "the Python deployment has not been taken over; its files are unchanged and the previous image still runs it: {}",
        refused.join("; ")
    ))
}

/// Write private files of this module's own, whole and in the given order.
fn publish(directory: &Path, files: &[(&str, &[u8])]) -> Result<()> {
    let root = Root::open(directory)?;
    for (name, bytes) in files {
        let staged = format!(".{}.new", name.trim_start_matches('.'));
        root.unlink(&staged)?;
        root.stage(&staged, bytes)?;
        root.replace(&staged, name)?;
    }
    Ok(())
}

/// The operator's model file, and the directory of the one the Host opens and may change. Once the
/// second is there, an upgrade never writes it again.
struct Models {
    source: PathBuf,
    directory: PathBuf,
}
impl Models {
    fn of(root: &Path) -> Self {
        Self {
            source: setting(
                root,
                "MODEL_PROFILES_FILE",
                "webui-config/model_profiles.toml",
            ),
            directory: root.join(MODELS),
        }
    }
    fn target(&self) -> PathBuf {
        self.directory.join(MODEL_FILE)
    }
    fn converted(&self) -> Result<Option<deployment::Converted>> {
        if self.target().try_exists()? {
            deployment::verify(&self.target()).map_err(|error| {
                crate::refused(
                    self.unnamed(&format!("{MODELS}/{MODEL_FILE}: {}", crate::said(&*error))),
                )
            })?;
            return Ok(None);
        }
        let converted = deployment::convert(&self.source).map_err(|error| {
            crate::refused(self.unnamed(&format!(
                "the model file MODEL_PROFILES_FILE names: {}",
                crate::said(&*error)
            )))
        })?;
        converted.fits(&self.source, &self.directory)?;
        Ok(Some(converted))
    }
    /// Convert and install the file unless its new form is there; what that left out.
    fn bring(&self) -> Result<Vec<String>> {
        let Some(converted) = self.converted()? else {
            return Ok(Vec::new());
        };
        self.install(&converted)?;
        Ok(converted.left_out)
    }
    /// An error without the value of the setting: a path can say who runs this.
    fn unnamed(&self, error: &str) -> String {
        let mut text = error.to_owned();
        let value = env::var("MODEL_PROFILES_FILE").unwrap_or_default();
        for path in [self.source.display().to_string(), value.trim().to_owned()] {
            if !path.is_empty() {
                text = text.replace(&path, "MODEL_PROFILES_FILE");
            }
        }
        text
    }
    fn install(&self, converted: &deployment::Converted) -> Result<()> {
        fs::create_dir_all(&self.directory)?;
        converted.fits(&self.source, &self.directory)?;
        let mut files = Vec::new();
        if let Some(secrets) = &converted.secrets {
            files.push((deployment::SECRETS, secrets.as_slice()));
        }
        // The Host opens this one, so it is there only when both are.
        files.push((MODEL_FILE, converted.configuration.as_slice()));
        publish(&self.directory, &files)
    }
}

/// The store an upgrade fills, and what is written into it to tell it from any other.
pub(crate) struct Mark<'a> {
    pub operation: &'a str,
    pub source_sha256: &'a str,
    /// False when the database can only be kept as history.
    pub carried: bool,
    pub accepted: bool,
}

pub async fn run(data: &Path, options: Options) -> Result<Value> {
    let root = options.deployment_root.canonicalize()?;
    let models = Models::of(&root);
    let source = data.join(SOURCE);
    let unfinished = Operation::unfinished(data)?;
    let placing = unfinished
        .as_ref()
        .is_some_and(|operation| operation.placing.is_some());
    if receipt(data)?.is_some() || placing {
        return finished(data, &source, unfinished, &models).await;
    }
    let waiting = "waiting_for_the_python_bot_to_stop";
    if data.join(CORE).try_exists()? {
        // A Host already owns this directory, and did not get there by an upgrade.
        if Owner::vacant(data)?.is_some() {
            if matches!(python(&source)?, Python::Runs) {
                return Ok(json!({"status":waiting}));
            }
            if let Some(unfinished) = unfinished {
                unfinished.abandon()?;
            }
        }
        return Ok(json!({"status":"host_present"}));
    }
    let before = state(&source)?;
    if before.is_null() {
        if matches!(python(&source)?, Python::Runs) {
            return Ok(json!({"status":waiting}));
        }
        // A killed run's copy of a database that has been moved away since.
        if let Some(unfinished) = unfinished {
            unfinished.abandon()?;
        }
        // Python Yuki was set up here and never started: only its model file needs a new form.
        let mut left_out = Vec::new();
        if deployment::needed(&models.source) {
            left_out = models.bring()?;
        }
        return Ok(json!({"status":"no_python_database","left_out":left_out}));
    }
    let accepted = env::var(ACCEPT).is_ok_and(|value| {
        ["yes", "true", "1"].contains(&value.trim().to_ascii_lowercase().as_str())
    });
    let mut refused = Vec::new();
    let converted = models.converted().unwrap_or_else(|error| {
        refused.push(crate::said(&*error));
        None
    });
    let left_out = converted
        .as_ref()
        .map(|converted| converted.left_out.clone())
        .unwrap_or_default();
    let soul = setting(&root, "SOUL_FILE", "character/SOUL.md");
    if !soul.is_file() {
        refused.push("SOUL_FILE: the persona in place of character/SOUL.md is missing".into());
    }
    if data.join(HISTORY).try_exists()? {
        // It can hold erasures that a new one would not know of.
        refused.push(
            "data/handoff.sqlite is there without the store it belongs to; move it away".into(),
        );
    }
    // SQLite would read it into the new store.
    if fs::metadata(sidecar(&data.join(CORE), "-wal")).is_ok_and(|meta| meta.len() > 0) {
        refused.push(
            "data/core.sqlite-wal is there without the store it belongs to; move it to that store"
                .into(),
        );
    }
    let Python::Stopped(_python) = python(&source)? else {
        // Nothing is read or written beside a running Bot. start.sh stops at this answer.
        if !accepted {
            refused.push(format!(
                "the Python Bot still runs, so data/yuki.db was not opened; stop it and run this again. \
                 {ACCEPT}=yes would let this wait for it, and keep as history only whatever cannot be taken over"
            ));
        }
        if !refused.is_empty() {
            return Err(refusal(&refused));
        }
        return Ok(json!({"status":waiting,"left_out":left_out}));
    };
    let mut operation = Operation::begin(data)?;
    let taking = Taking {
        source: &source,
        before: &before,
        models: &models,
        converted: converted.as_ref(),
        accepted,
    };
    let owner = match taking.carry(&operation, refused).await {
        Ok((owner, receipt)) => {
            operation.placing = Some(receipt);
            owner
        }
        Err(error) => {
            operation.abandon()?;
            return Err(error);
        }
    };
    let mut report = operation.placing.clone().unwrap_or_default();
    operation.note()?;
    operation.place()?;
    drop(owner);
    report["status"] = json!("complete");
    Ok(report)
}

/// A takeover that is over, but perhaps for its last step. Nothing is taken over again: the stores are
/// the ones the receipt speaks of, and the Python database is still the one they were made from.
async fn finished(
    data: &Path,
    source: &Path,
    unfinished: Option<Operation>,
    models: &Models,
) -> Result<Value> {
    let Some(_owner) = Owner::vacant(data)? else {
        // The Host runs. It holds the Python Bot's lock and has checked the rest.
        return Ok(json!({"status":"complete","replayed":true,"host_running":true}));
    };
    let Python::Stopped(_python) = python(source)? else {
        return Ok(json!({"status":"waiting_for_the_python_bot_to_stop"}));
    };
    if let Some(unfinished) = unfinished {
        if unfinished.placing.is_some() {
            unfinished.place()?;
        } else {
            // A run killed while it compared, or after its receipt.
            unfinished.abandon()?;
        }
    }
    let mut receipt = receipt(data)?.ok_or("the upgrade has no receipt")?;
    stores(data, &receipt).await?;
    let now = state(source)?;
    if !now.is_null() && receipt["source"] != now {
        let operation = Operation::begin(data)?;
        let read = async { handoff::raw_digest(&snapshot(&operation, source).await?) }.await;
        operation.abandon()?;
        if receipt["source_sha256"] != read?.as_str() {
            return Err(crate::refused(format!(
                "data/yuki.db has changed since it was taken over, which happens once; nothing was changed. \
                 Put the data/yuki.db back that was taken over, or, {START_OVER}"
            )));
        }
        if state(source)? != now {
            return Err(crate::refused(
                "data/yuki.db changed while it was read; stop whatever writes it",
            ));
        }
        // The same content in a file of another age.
        receipt["source"] = now;
        publish(data, &[(RECEIPT, serde_json::to_vec(&receipt)?.as_slice())])?;
    }
    let mut left_out = Vec::new();
    if !models.target().try_exists()? {
        left_out = models.bring()?;
    }
    Ok(json!({"status":"complete","replayed":true,"left_out":left_out}))
}

/// A receipt counts only beside the two stores it was written for.
async fn stores(data: &Path, receipt: &Value) -> Result<()> {
    let refuse = |name: &str, what: &str| {
        Err(crate::refused(format!(
            "data/{name} {what}; put the one back that belongs to data/{RECEIPT}, or, {START_OVER}"
        )))
    };
    for name in [CORE, HISTORY] {
        if !data.join(name).try_exists()? {
            return refuse(
                name,
                "is missing, though the upgrade that made it was finished",
            );
        }
    }
    let mark = json!([receipt["operation"], receipt["source_sha256"]]);
    if !store::upgraded(data)
        .await
        .is_some_and(|(operation, digest)| json!([operation, digest]) == mark)
    {
        return refuse(
            CORE,
            "is not the store the finished upgrade filled, or an older one",
        );
    }
    let watermark = receipt["history"]["watermark"].as_i64().unwrap_or(0);
    // A later `import-history` may have gone on from it.
    if !handoff::imported(&data.join(HISTORY))
        .await
        .is_some_and(|(digest, mark)| {
            mark > watermark || mark == watermark && receipt["source_sha256"] == digest.as_str()
        })
    {
        return refuse(HISTORY, "is not the one the finished upgrade made");
    }
    Ok(())
}

/// A stopped Python deployment, and what was decided about it before it was opened.
struct Taking<'a> {
    source: &'a Path,
    before: &'a Value,
    models: &'a Models,
    converted: Option<&'a deployment::Converted>,
    accepted: bool,
}
impl Taking<'_> {
    /// What the copy holds, and whether the live import can read it.
    async fn examine(
        &self,
        operation: &Operation,
        mut refused: Vec<String>,
    ) -> Result<(PathBuf, Contents, bool)> {
        let read: Result<_> = async {
            let copy = snapshot(operation, self.source).await?;
            let found = contents(&copy).await?;
            let missing = live::missing(&copy).await?;
            Ok((copy, found, missing))
        }
        .await;
        let (copy, found, missing) = match read {
            Ok(read) => read,
            Err(error) => {
                refused.push(crate::said(&*error));
                return Err(refusal(&refused));
            }
        };
        refused.extend(refusals(&found, &missing, self.accepted));
        if refused.is_empty() {
            Ok((copy, found, missing.is_empty()))
        } else {
            Err(refusal(&refused))
        }
    }

    /// Make both stores beside the copy, whole and checked, and the receipt that describes them.
    async fn carry(&self, operation: &Operation, refused: Vec<String>) -> Result<(Owner, Value)> {
        let (copy, found, whole) = self.examine(operation, refused).await?;
        let owner = Owner::upgrading(&operation.data)?;
        let work = operation.work();
        let digest = handoff::raw_digest(&copy)?;
        let carried = whole && MISSED.iter().any(|table| found.rows.contains_key(*table));
        store::bootstrap(&work).await?;
        let mark = Mark {
            operation: &operation.id,
            source_sha256: &digest,
            carried,
            accepted: self.accepted,
        };
        let memory = store::take_over(&work, &copy, &found, &mark)
            .await
            .map_err(|error| refusal(&[crate::said(&*error)]))?;
        let history =
            handoff::import_upgrade(&work.join(HISTORY), copy, found.last_event, carried).await?;
        for name in [CORE, HISTORY] {
            if sidecar(&work.join(name), "-wal").try_exists()? {
                return Err("a new store was not closed".into());
            }
        }
        if state(self.source)? != *self.before {
            return Err(crate::refused(
                "data/yuki.db changed while it was read; stop whatever writes it",
            ));
        }
        let mut left_out = Vec::new();
        if let Some(converted) = self.converted {
            self.models.install(converted)?;
            left_out.clone_from(&converted.left_out);
        }
        let only_there: BTreeMap<_, _> = found
            .rows
            .iter()
            .filter(|(name, _)| !handoff::reads(name))
            .collect();
        let receipt = json!({"version":3,"operation":operation.id,"source_sha256":digest,"imported":carried,"live":memory,
            "source":self.before,"revision":found.revision,"character":found.character,"history":history,
            "only_in_python_database":only_there,"model_profiles":format!("{MODELS}/{MODEL_FILE}"),"left_out":left_out});
        Ok((owner, receipt))
    }
}
