//! Take over the deployment directory of a Python Yuki 4.2.x, in place. `yuki setup
//! platforms-migrate` runs this before the new containers start, and deploy/start.sh runs it again
//! before the Host: whichever finds the Python Bot stopped does the work, once.
//!
//! The Python database, the model file, the persona and .env are read and never written, so the
//! previous image still runs. New files: `data/handoff.sqlite` (the history importer's), a converted
//! model file in `webui-config/yuki-core/`, the Host's own `data/core.sqlite` with the people,
//! accounts, groups, chats, memories and schedules (`live`), and the receipt. Only what that cannot
//! carry is refused by name, until the operator accepts in .env that it stays history.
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
    fs::{self, File},
    io,
    path::{Path, PathBuf},
    time::UNIX_EPOCH,
};

const SOURCE: &str = "yuki.db";
const RECEIPT: &str = ".python-upgrade.json";
const WORK: &str = ".python-upgrade";
/// An unfinished upgrade: its id, and whether it has made `core.sqlite`. Without the second that file
/// would look like a Host's own, and the next run would leave the Python database behind.
const BEGUN: &str = ".python-upgrade.begun";
/// The same id inside `WORK`. A directory without it is somebody else's and is never removed.
const MARKER: &str = "operation";
/// Where the converted model file goes, below the deployment root. start.sh names the same place.
const MODELS: &str = "webui-config/yuki-core";
const MODEL_FILE: &str = "model_profiles.toml";
const ACCEPT: &str = "YUKI_UPGRADE_HISTORY_ONLY";
/// What an operator would miss first. Without a row in any of these there is nothing to lose.
const MISSED: [&str; 4] = ["persons", "spaces", "chat_events", "memory_facts"];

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

/// The lock the Python Bot holds while it runs; None when it runs now. The file is there once a
/// Bot has started. Without it the database itself is locked, so that a refusal writes nothing.
fn stopped(source: &Path) -> Result<Option<File>> {
    let path = sidecar(source, ".application.lock");
    let file = match fs::symlink_metadata(&path) {
        Ok(meta) if meta.is_file() => File::open(path)?,
        Ok(_) => {
            return Err(crate::refused(
                "data/yuki.db.application.lock is not a regular file",
            ));
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => File::open(source)?,
        Err(error) => return Err(error.into()),
    };
    match file.try_lock() {
        Ok(()) => Ok(Some(file)),
        Err(fs::TryLockError::WouldBlock) => Ok(None),
        Err(fs::TryLockError::Error(error)) => Err(error.into()),
    }
}

/// One upgrade, from before its first file to after its receipt.
struct Operation {
    data: PathBuf,
    id: String,
    /// `core.sqlite` is this upgrade's, so the note stays until a receipt takes its place.
    store: bool,
}
impl Operation {
    fn unfinished(data: &Path) -> Result<Option<Self>> {
        let bytes = match fs::read(data.join(BEGUN)) {
            Ok(bytes) => bytes,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(error.into()),
        };
        let note: Value = serde_json::from_slice(&bytes).unwrap_or_default();
        let id = note["operation"]
            .as_str()
            .filter(|id| !id.is_empty())
            .ok_or_else(|| crate::refused("data/.python-upgrade.begun is damaged"))?;
        Ok(Some(Self {
            data: data.to_owned(),
            id: id.to_owned(),
            store: note["store"] == true,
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
            store: false,
        };
        begun.note()?;
        Ok(begun)
    }
    fn note(&self) -> Result<()> {
        let note = json!({"operation":self.id,"store":self.store}).to_string();
        publish(&self.data, &[(BEGUN, note.as_bytes())])
    }
    /// Remove the copy an earlier run left. A directory without this operation's id stays, whatever it
    /// holds; an empty one holds nothing to lose.
    fn clean(&self) -> Result<()> {
        let directory = self.data.join(WORK);
        match fs::symlink_metadata(&directory) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(()),
            Err(error) => return Err(error.into()),
            Ok(meta) if meta.is_dir() => {}
            Ok(_) => {
                return Err(crate::refused(
                    "data/.python-upgrade is not this upgrade's; move it away",
                ));
            }
        }
        if self.owns() {
            // The marker goes last, so that an interrupted removal can still be finished.
            for suffix in ["", "-wal", "-shm", "-journal"] {
                let file = sidecar(&directory.join("source.sqlite"), suffix);
                match fs::remove_file(file) {
                    Err(error) if error.kind() != io::ErrorKind::NotFound => {
                        return Err(error.into());
                    }
                    _ => {}
                }
            }
            fs::remove_dir_all(&directory)?;
            return Ok(());
        }
        fs::remove_dir(&directory)
            .map_err(|_| crate::refused("data/.python-upgrade is not this upgrade's; move it away"))
    }
    fn owns(&self) -> bool {
        fs::read(self.data.join(WORK).join(MARKER)).is_ok_and(|id| id == self.id.as_bytes())
    }
    fn finish(self) -> Result<()> {
        Root::open(&self.data)?.unlink(BEGUN)
    }
}

/// The private copy the importer reads. It holds every message, so it never outlives the run.
struct Snapshot<'a>(&'a Operation);
impl<'a> Snapshot<'a> {
    fn take(operation: &'a Operation, source: &Path) -> Result<Self> {
        if sidecar(source, "-journal").try_exists()? {
            return Err(crate::refused(
                "data/yuki.db has an unfinished transaction (yuki.db-journal); start and stop the previous image once",
            ));
        }
        operation.clean()?;
        let directory = operation.data.join(WORK);
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(&directory)?;
        fs::write(directory.join(MARKER), &operation.id)?;
        let copy = Self(operation);
        for suffix in ["", "-wal"] {
            let from = sidecar(source, suffix);
            if from.try_exists()? {
                fs::copy(from, sidecar(&copy.database(), suffix))
                    .map_err(|error| format!("data/yuki.db could not be copied: {error}"))?;
            }
        }
        Ok(copy)
    }
    async fn contents(&self) -> Result<Contents> {
        settle(&self.database()).await?;
        contents(&self.database()).await
    }
    fn database(&self) -> PathBuf {
        self.0.data.join(WORK).join("source.sqlite")
    }
}
impl Drop for Snapshot<'_> {
    fn drop(&mut self) {
        let _ = self.0.clean();
    }
}

/// Bring the WAL into the copy and check the whole of it.
async fn settle(copy: &Path) -> Result<()> {
    let options = SqliteConnectOptions::new()
        .filename(copy)
        .pragma("trusted_schema", "OFF");
    let mut db = SqliteConnection::connect_with(&options).await?;
    let result: Result<()> = async {
        let (busy, _, _): (i64, i64, i64) = sqlx::query_as("PRAGMA wal_checkpoint(TRUNCATE)")
            .fetch_one(&mut db)
            .await?;
        let mode: String = sqlx::query_scalar("PRAGMA journal_mode=DELETE")
            .fetch_one(&mut db)
            .await?;
        let integrity: Vec<String> = sqlx::query_scalar("PRAGMA integrity_check")
            .fetch_all(&mut db)
            .await?;
        if busy != 0 || mode != "delete" || integrity != ["ok"] {
            return Err(crate::refused("data/yuki.db fails its integrity check"));
        }
        Ok(())
    }
    .await;
    db.close().await?;
    result
}

/// What the Python database holds.
pub(crate) struct Contents {
    revision: String,
    /// The newest message there ever was, not the newest there is: a forget may have removed that one.
    last_event: i64,
    /// The highest number each table has given out. It never goes back, except in an older database.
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

/// Whether an older database took the place of the one already taken over.
fn stale(earlier: &Value, found: &Contents) -> bool {
    let before = earlier["history"]["watermark"].as_i64().unwrap_or(0);
    // Another revision may have built a table anew. The messages keep their numbers through that.
    let lower = earlier["revision"] == found.revision.as_str()
        && earlier["marks"].as_object().is_some_and(|marks| {
            marks.iter().any(|(table, mark)| {
                mark.as_i64().unwrap_or(0) > found.marks.get(table).copied().unwrap_or(0)
            })
        });
    found.last_event < before || lower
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

pub async fn run(data: &Path, options: Options) -> Result<Value> {
    let root = options.deployment_root.canonicalize()?;
    let models = Models::of(&root);
    let source = data.join(SOURCE);
    let before = state(&source)?;
    if before.is_null() {
        // A killed run's copy of a database that has been moved away since.
        if let Some(unfinished) = Operation::unfinished(data)? {
            unfinished.clean()?;
        }
        // Python Yuki was set up here and never started: only its model file needs a new form.
        let mut left_out = Vec::new();
        if deployment::needed(&models.source)
            && let Some(converted) = models.converted()?
        {
            models.install(&converted)?;
            left_out = converted.left_out;
        }
        return Ok(json!({"status":"no_python_database","left_out":left_out}));
    }
    let earlier = receipt(data)?;
    match &earlier {
        // One without this mark was written before there was a live import.
        Some(receipt)
            if receipt["source"] == before
                && receipt["imported"].is_boolean()
                && models.target().try_exists()? =>
        {
            // A run killed after its receipt may have left the copy of every message behind.
            if let Some(unfinished) = Operation::unfinished(data)? {
                unfinished.clean()?;
                unfinished.finish()?;
            }
            return Ok(json!({"status":"complete","replayed":true}));
        }
        // A Host already owns this directory, and did not get there by an upgrade.
        None if data.join("core.sqlite").try_exists()?
            && !Operation::unfinished(data)?.is_some_and(|unfinished| unfinished.store) =>
        {
            return Ok(json!({"status":"host_present"}));
        }
        _ => {}
    }
    let accepted_now = env::var(ACCEPT).is_ok_and(|value| {
        ["yes", "true", "1"].contains(&value.trim().to_ascii_lowercase().as_str())
    });
    let accepted = accepted_now || earlier.is_some();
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
    let Some(_python) = stopped(&source)? else {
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
        return Ok(json!({"status":"waiting_for_the_python_bot_to_stop","left_out":left_out}));
    };
    let mut operation = Operation::begin(data)?;
    let taking = Taking {
        source: &source,
        before: &before,
        earlier: earlier.as_ref(),
        models: &models,
        converted: converted.as_ref(),
        accepted,
        accepted_now,
    };
    match taking.run(&mut operation, refused).await {
        Ok(mut report) => {
            operation.finish()?;
            report["status"] = json!("complete");
            Ok(report)
        }
        Err(error) => {
            // The note outlives a refusal only beside a store, or a copy, that this upgrade made.
            if !operation.store && !operation.owns() {
                operation.finish()?;
            }
            Err(error)
        }
    }
}

/// A stopped Python deployment, and what was decided about it before it was opened.
struct Taking<'a> {
    source: &'a Path,
    before: &'a Value,
    earlier: Option<&'a Value>,
    models: &'a Models,
    converted: Option<&'a deployment::Converted>,
    accepted: bool,
    accepted_now: bool,
}
impl Taking<'_> {
    /// Asked right before each store commits what was read.
    fn unchanged(&self) -> Result<()> {
        if state(self.source)? != *self.before {
            return Err(crate::refused(
                "data/yuki.db changed while it was read; stop whatever writes it",
            ));
        }
        Ok(())
    }

    /// What the copy holds, and whether the live import can read it.
    async fn examine(
        &self,
        copy: &Snapshot<'_>,
        mut refused: Vec<String>,
    ) -> Result<(Contents, bool)> {
        let read: Result<(Contents, Vec<String>)> = async {
            let found = copy.contents().await?;
            Ok((found, live::missing(&copy.database()).await?))
        }
        .await;
        let (found, missing) = match read {
            Ok(read) => read,
            Err(error) => {
                refused.push(crate::said(&*error));
                return Err(refusal(&refused));
            }
        };
        refused.extend(refusals(&found, &missing, self.accepted));
        if self.earlier.is_some_and(|earlier| stale(earlier, &found)) {
            refused.push(
                "data/yuki.db is older than the one already taken over; put the newer one back"
                    .into(),
            );
        }
        if refused.is_empty() {
            Ok((found, missing.is_empty()))
        } else {
            Err(refusal(&refused))
        }
    }

    async fn run(&self, operation: &mut Operation, refused: Vec<String>) -> Result<Value> {
        let data = operation.data.clone();
        // The note says so before the store is made. An earlier receipt already says it.
        let mut store = operation.store;
        let result = {
            let copy = Snapshot::take(operation, self.source)?;
            self.carry(&data, &copy, refused, &mut store).await
        };
        operation.store = store;
        // Gone before the receipt: after it the next run has nothing more to do.
        operation.clean()?;
        let report = result?;
        let bytes = serde_json::to_vec(&report)?;
        publish(&data, &[(RECEIPT, bytes.as_slice())])?;
        Ok(report)
    }

    async fn carry(
        &self,
        data: &Path,
        copy: &Snapshot<'_>,
        refused: Vec<String>,
        made: &mut bool,
    ) -> Result<Value> {
        let (found, whole) = self.examine(copy, refused).await?;
        let owner = Owner::acquire(data)?;
        // A database with nothing in it needs no store made for it here.
        let carried = whole && MISSED.iter().any(|table| found.rows.contains_key(*table));
        let unchanged = || self.unchanged();
        let (memory, withheld) = if carried {
            if self.earlier.is_none() && !*made {
                *made = true;
                Operation {
                    data: data.to_owned(),
                    id: copy.0.id.clone(),
                    store: true,
                }
                .note()?;
            }
            store::bootstrap(&owner.data).await?;
            let taken = store::take_over(
                &owner.data,
                &copy.database(),
                &found,
                self.accepted_now,
                &unchanged,
            );
            taken
                .await
                .map_err(|error| refusal(&[crate::said(&*error)]))?
        } else {
            (Value::Null, Vec::new())
        };
        let history = handoff::import_upgrade(
            &owner,
            copy.database(),
            found.last_event,
            withheld,
            &unchanged,
        )
        .await?;
        self.unchanged()?;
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
        Ok(
            json!({"version":2,"imported":carried,"live":memory,"source":self.before,"revision":found.revision,
            "marks":found.marks,"character":found.character,"history":history,"only_in_python_database":only_there,
            "model_profiles":format!("{MODELS}/{MODEL_FILE}"),"left_out":left_out}),
        )
    }
}
