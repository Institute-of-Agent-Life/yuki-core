//! Take over the deployment directory of a Python Yuki 4.2.x, in place and once. `yuki setup
//! platforms-migrate` runs this before the new containers start, and deploy/start.sh runs it again
//! before the Host: whichever finds the Python Bot stopped does the work.
//!
//! The Python database, the model file, the persona and .env are read and never written, so the
//! previous image still runs until then. The Host's own `core.sqlite` with the people, accounts,
//! groups, chats, memories and schedules (`live`) and `handoff.sqlite` with the states of old work
//! are both made and checked in a private directory of a name nobody can guess. Its record says what they
//! were made from. Everything it names is compared once more, then the model file and the stores are moved
//! into place, then the receipt is written. Only what cannot be carried is refused by name, until the operator accepts in .env that
//! it stays history.
//!
//! A finished takeover is not repeated: from then on this store is the newer one. The same Python
//! database is left alone, a changed one is refused with the two ways out.
mod live;
pub(crate) use live::{import, milliseconds, now, room, taken_back};

use crate::{
    Result, config::Owner, handoff, media::blob::Root, model::profile_store::deployment, store,
};
use serde_json::{Value, json};
use sqlx::{Connection, SqliteConnection, sqlite::SqliteConnectOptions};
use std::{
    collections::{BTreeMap, BTreeSet},
    env,
    fs::{self, File, OpenOptions},
    io::{self, Read, Seek, SeekFrom},
    path::{Path, PathBuf},
    time::UNIX_EPOCH,
};

const SOURCE: &str = "yuki.db";
const RECEIPT: &str = ".python-upgrade.json";
/// The directory of one run, and in it the record that both stores are whole and what they were made from.
/// Without the record a run was killed while it read, and made nothing anywhere else.
const WORK: &str = ".python-upgrade-";
const RECORD: &str = "operation.json";
/// The first file of such a directory. One that holds anything without it was not made by a run.
const BEGUN: &str = "begun.json";
/// The names of the model settings the latest conversion without a database left out. It has no receipt that says
/// them.
const LEFT_OUT: &str = "model-settings-left-out.json";
/// What a conversion of the model file is about to install, beside it until both files are there.
const CONVERSION: &str = ".python-upgrade-models.json";
/// What a run makes there, each SQLite file with whatever SQLite puts beside it.
const DATABASES: [&str; 3] = ["source.sqlite", CORE, HISTORY];
/// Where the converted model file goes, below the deployment root. start.sh names the same place.
const MODELS: &str = "webui-config/yuki-core";
const MODEL_FILE: &str = "model_profiles.toml";
const CORE: &str = "core.sqlite";
const HISTORY: &str = "handoff.sqlite";
const ACCEPT: &str = "YUKI_UPGRADE_HISTORY_ONLY";
/// What an operator would miss first. Without a row in any of these there is nothing to lose.
const MISSED: [&str; 4] = ["persons", "spaces", "chat_events", "memory_facts"];
const WAITING: &str = "waiting_for_the_python_bot_to_stop";
/// Another process owns the data directory: a Host, or another upgrade.
const BUSY: &str = "data_directory_busy";

/// The second way out, for the stores in place and for what an unfinished run still has.
fn start_over(also: &str) -> String {
    format!(
        "to start over from the Python database, move data/core.sqlite with any -wal and -shm file, data/handoff.sqlite and data/.python-upgrade.json{also} away together; \
         what this version wrote since is then left behind, and whoever was forgotten in it has to be forgotten again"
    )
}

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

/// The size and times of the database and its WAL; null when there is no database. A program can set the time of
/// the last write, but not that of the last change to the file's own entry.
fn state(source: &Path) -> Result<Value> {
    let mut files = Vec::new();
    for path in [source.to_owned(), sidecar(source, "-wal")] {
        files.push(match fs::symlink_metadata(&path) {
            Ok(meta) if meta.is_file() => {
                let modified = meta.modified()?.duration_since(UNIX_EPOCH)?.as_nanos();
                let mut state = json!({"bytes":meta.len(),"modified":modified.to_string()});
                #[cfg(unix)]
                {
                    use std::os::unix::fs::MetadataExt;
                    state["changed"] = json!(format!("{}.{:09}", meta.ctime(), meta.ctime_nsec()));
                }
                state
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

/// The previous image makes this file before it opens the database, and keeps it locked while it runs. `make`
/// makes it here too, so that both look at the same one; without it a missing file means that no Bot ever ran.
fn python(source: &Path, make: bool) -> Result<Python> {
    let lock = locked(source, make)?;
    // A Bot can have made the file since. Then it has made its database too, or stops at the lock.
    if matches!(lock, Python::Stopped(None))
        && (sidecar(source, ".application.lock").try_exists()? || source.try_exists()?)
    {
        return locked(source, true);
    }
    Ok(lock)
}
fn locked(source: &Path, make: bool) -> Result<Python> {
    let path = sidecar(source, ".application.lock");
    let file = match fs::symlink_metadata(&path) {
        Ok(meta) if meta.is_file() => File::open(path)?,
        Ok(_) => {
            return Err(crate::refused(
                "data/yuki.db.application.lock is not a regular file",
            ));
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            if !make {
                return Ok(Python::Stopped(None));
            }
            let file = OpenOptions::new()
                .read(true)
                .append(true)
                .create(true)
                .open(&path)?;
            #[cfg(unix)]
            {
                // The previous image writes into it, and can run as another account than this command.
                use std::os::unix::fs::{MetadataExt, fchown};
                let directory = source.parent().ok_or("a database without a directory")?;
                let owner = fs::metadata(source).or_else(|_| fs::metadata(directory))?;
                match fchown(&file, Some(owner.uid()), Some(owner.gid())) {
                    Err(error) if error.kind() != io::ErrorKind::PermissionDenied => {
                        return Err(error.into());
                    }
                    _ => {}
                }
            }
            file
        }
        Err(error) => return Err(error.into()),
    };
    match file.try_lock() {
        Ok(()) => Ok(Python::Stopped(Some(file))),
        Err(fs::TryLockError::WouldBlock) => Ok(Python::Runs),
        Err(fs::TryLockError::Error(error)) => Err(error.into()),
    }
}

/// Refuse while an upgrade has made its stores and not put them in place.
fn no_unfinished(data: &Path, receipt: Option<&Value>) -> Result<()> {
    let open = Operation::all(data)?.into_iter().any(|operation| {
        operation.record.is_some()
            && receipt.is_none_or(|receipt| receipt["operation"] != operation.id.as_str())
    });
    if open {
        return Err(crate::refused(
            "the upgrade of this directory is not finished; run `yuki-core upgrade` again",
        ));
    }
    Ok(())
}

/// What a Host asks before it owns a data directory. It holds the Python Bot's lock from here on, so
/// the previous image cannot start beside it, and it does not run on half an upgrade or beside a
/// database that has gone on without it. It holds that lock too when the database was moved away: the
/// previous image would make a new one.
pub(crate) fn host_guard(data: &Path) -> Result<Option<File>> {
    let source = data.join(SOURCE);
    // The lock comes first, and what the files say is read under it. Where no Python Bot ever was, there is none.
    let Python::Stopped(held) = python(&source, receipt(data)?.is_some())? else {
        return Err(crate::refused(
            "the Python Bot of this directory still runs; stop it first",
        ));
    };
    let receipt = receipt(data)?;
    no_unfinished(data, receipt.as_ref())?;
    if state(&source)?.is_null() {
        return Ok(held);
    }
    let now = state(&source)?;
    if receipt.is_some_and(|receipt| receipt["source"] != now) {
        return Err(crate::refused(
            "data/yuki.db is not as the upgrade left it; run `yuki-core upgrade` to have it compared",
        ));
    }
    Ok(held)
}

/// Asked before any store is opened or made here: the receipt and the marks in both stores say the same, or
/// there are none. A new store in place of a lost one would look like lost memory.
pub(crate) async fn whole(data: &Path) -> Result<()> {
    let receipt = receipt(data)?;
    no_unfinished(data, receipt.as_ref())?;
    if let Some(receipt) = receipt {
        return stores(data, &receipt).await;
    }
    unmarked(data).await?;
    if data.join(SOURCE).try_exists()?
        && !data.join(CORE).try_exists()?
        && !data.join(".cutover").try_exists()?
    {
        return Err(crate::refused(
            "data/yuki.db has not been taken over; run `yuki-core upgrade` first",
        ));
    }
    Ok(())
}

/// Without a receipt no store may say that an upgrade filled it.
async fn unmarked(data: &Path) -> Result<()> {
    for (name, marked) in [
        (CORE, store::upgraded(data).await.is_some()),
        (
            HISTORY,
            handoff::takeover(&data.join(HISTORY)).await.is_some(),
        ),
    ] {
        if marked {
            return Err(crate::refused(format!(
                "data/{name} was filled by an upgrade whose data/{RECEIPT} is missing; put that back, or, {}",
                start_over("")
            )));
        }
    }
    Ok(())
}

/// One run that reads the Python database, and what it made.
struct Operation {
    data: PathBuf,
    id: String,
    /// Whether its own first file, or its record, is there.
    own: bool,
    /// Once both stores are whole: the digest they were made from, the model file, and the receipt.
    record: Option<Value>,
}
impl Operation {
    /// Every run that has left something here.
    fn all(data: &Path) -> Result<Vec<Self>> {
        let mut found = Vec::new();
        for item in fs::read_dir(data)? {
            let item = item?;
            let name = item.file_name();
            let Some(id) = name
                .to_str()
                .and_then(|name| name.strip_prefix(WORK))
                .filter(|id| {
                    id.len() == 32
                        && id
                            .bytes()
                            .all(|byte| byte.is_ascii_alphanumeric() || b"-_".contains(&byte))
                })
            else {
                continue;
            };
            let mut operation = Self {
                data: data.to_owned(),
                id: id.to_owned(),
                own: false,
                record: None,
            };
            if !item.file_type()?.is_dir() {
                return Err(operation.foreign());
            }
            match fs::read(item.path().join(RECORD)) {
                Ok(bytes) => {
                    let record = serde_json::from_slice::<Value>(&bytes)
                        .ok()
                        .filter(|record| record["operation"] == id && record["receipt"].is_object())
                        .ok_or_else(|| operation.foreign())?;
                    operation.own = true;
                    operation.record = Some(record);
                }
                Err(error) if error.kind() == io::ErrorKind::NotFound => {}
                Err(error) => return Err(error.into()),
            }
            if let Some(begun) = optional(&item.path().join(BEGUN))? {
                operation.own |= serde_json::from_slice::<Value>(&begun)
                    .is_ok_and(|begun| begun == operation.begun());
            }
            found.push(operation);
        }
        Ok(found)
    }
    fn begin(data: &Path) -> Result<Self> {
        let begun = Self {
            data: data.to_owned(),
            id: crate::host::personal::credentials::random::<24>()?,
            own: true,
            record: None,
        };
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        builder.create(begun.work())?;
        // Before anything of the Python database is in it.
        let first = serde_json::to_vec(&begun.begun())?;
        publish(&begun.work(), &begun.id, &[(BEGUN, first.as_slice())])?;
        Ok(begun)
    }
    fn begun(&self) -> Value {
        json!({"made_by":"yuki-core upgrade","operation":self.id})
    }
    fn name(&self) -> String {
        format!("{WORK}{}", self.id)
    }
    fn work(&self) -> PathBuf {
        self.data.join(self.name())
    }
    fn foreign(&self) -> Box<dyn std::error::Error + Send + Sync> {
        crate::refused(format!(
            "data/{} holds something that is not this upgrade's; it was kept. Move it away",
            self.name()
        ))
    }
    /// Write down that both stores are whole. From here on the next run finishes this one.
    fn keep(&mut self, record: Value) -> Result<()> {
        let bytes = serde_json::to_vec(&record)?;
        publish(&self.work(), &self.id, &[(RECORD, bytes.as_slice())])?;
        self.record = Some(record);
        Ok(())
    }
    /// Remove what a run makes, and only that, from a directory a run made. What says so goes last, so that this can
    /// be interrupted too.
    fn clean(&self) -> Result<()> {
        let directory = self.work();
        // Killed while it wrote its first file, it has only that one, under a name nobody else gives it.
        let mut known = BTreeSet::from([staged(BEGUN, &self.id)]);
        if self.own {
            known.extend([RECORD, BEGUN].map(str::to_owned));
            known.insert(staged(RECORD, &self.id));
        }
        for name in DATABASES.iter().filter(|_| self.own) {
            for suffix in ["", "-wal", "-shm", "-journal"] {
                known.insert(format!("{name}{suffix}"));
            }
        }
        let mut names = Vec::new();
        for item in fs::read_dir(&directory)? {
            let item = item?;
            let name = item
                .file_name()
                .into_string()
                .ok()
                .filter(|name| known.contains(name))
                .ok_or_else(|| self.foreign())?;
            if !item.file_type()?.is_file() {
                return Err(self.foreign());
            }
            names.push(name);
        }
        names.sort_by_key(|name| (name == BEGUN, name == RECORD));
        for name in names {
            fs::remove_file(directory.join(name))?;
        }
        Ok(fs::remove_dir(directory)?)
    }

    fn refuse<T>(&self, what: &str) -> Result<T> {
        Err(crate::refused(format!(
            "an interrupted upgrade cannot be finished, and nothing was moved: {what}; put it back as it was, or, {}",
            start_over(&format!(" and data/{}", self.name()))
        )))
    }

    /// Compare everything the record names before the first of it is moved. Answers with the receipt, and the
    /// model file if that is still to be installed.
    async fn check(
        &self,
        source: &Path,
        models: &Models,
    ) -> Result<(Value, Option<deployment::Converted>)> {
        let record = self.record.as_ref().ok_or("nothing to place")?;
        let mut receipt = record["receipt"].clone();
        let digest = &record["source_sha256"];
        if receipt["operation"] != self.id.as_str() || receipt["source_sha256"] != *digest {
            return self.refuse("its receipt is not its own");
        }
        for name in [CORE, HISTORY] {
            let made = self.work().join(name).try_exists()?;
            let directory = match (made, self.data.join(name).try_exists()?) {
                (true, false) => self.work(),
                (false, true) => self.data.clone(),
                (true, true) => {
                    return self.refuse(&format!("another data/{name} is in the way of its own"));
                }
                (false, false) => return self.refuse(&format!("its data/{name} is missing")),
            };
            // SQLite would read it into the new store.
            if made && leftover_wal(&self.data.join(name)) {
                return self.refuse(&format!(
                    "data/{name}-wal is there without the store it belongs to"
                ));
            }
            let mark = if name == CORE {
                store::upgraded(&directory).await
            } else {
                handoff::takeover(&directory.join(name))
                    .await
                    .map(|takeover| (takeover.operation, takeover.source_sha256))
            };
            if !mark.is_some_and(|(id, read)| id == self.id && *digest == read.as_str()) {
                return self.refuse(&format!("data/{name} is not the store it made"));
            }
        }
        let now = state(source)?;
        if now.is_null() {
            return self.refuse("data/yuki.db, which it was reading, is missing");
        }
        if receipt["source"] != now {
            if compared(&self.data, source, &receipt).await?.is_none() || state(source)? != now {
                return self.refuse("data/yuki.db has changed since it was read");
            }
            receipt["source"] = now;
        }
        let made = &record["models"];
        if made.is_null() {
            return Ok((receipt, None));
        }
        models.recover()?;
        let again = models.convert()?;
        if again.mark() != *made {
            return self
                .refuse("the model file MODEL_PROFILES_FILE names, or its keys, have changed");
        }
        if models.target().try_exists()? {
            if !models.holds(made)? {
                return self.refuse(&format!(
                    "the model file in {MODELS}, or the keys beside it, are not the ones it made"
                ));
            }
            return Ok((receipt, None));
        }
        again.fits(&models.source, &models.directory)?;
        Ok((receipt, Some(again)))
    }

    /// Install the model file and move both stores to where the Host looks for them, then end with the receipt.
    /// A run that was killed in here is finished by the next one, from what still has to be moved.
    async fn place(&self, source: &Path, models: &Models) -> Result<Value> {
        let (receipt, converted) = self.check(source, models).await?;
        if let Some(converted) = converted {
            models.install(&converted, &self.id)?;
        }
        for name in [HISTORY, CORE] {
            let made = self.work().join(name);
            if made.try_exists()? {
                fs::rename(made, self.data.join(name))?;
            }
        }
        #[cfg(unix)]
        File::open(&self.data)?.sync_all()?;
        // The previous image writes into its database before it takes its lock, and nothing here can stop that.
        still(source, &receipt["source"])?;
        let bytes = serde_json::to_vec(&receipt)?;
        publish(&self.data, &self.id, &[(RECEIPT, bytes.as_slice())])?;
        still(source, &receipt["source"])?;
        self.clean()?;
        Ok(receipt)
    }
}

/// Say so when something wrote the Python database while it was taken over. The next run compares it.
fn still(source: &Path, before: &Value) -> Result<()> {
    if state(source)? == *before {
        return Ok(());
    }
    Err(crate::refused(
        "data/yuki.db was written while it was taken over, so this is not called complete. The previous image writes it when its container \
         starts, before its Bot does: stop that container and switch off its restart, then run this again",
    ))
}

fn optional(path: &Path) -> Result<Option<Vec<u8>>> {
    match fs::read(path) {
        Ok(bytes) => Ok(Some(bytes)),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error.into()),
    }
}

fn leftover_wal(database: &Path) -> bool {
    fs::metadata(sidecar(database, "-wal")).is_ok_and(|meta| meta.len() > 0)
}

/// Commits a killed Python Bot left in the WAL and nowhere else, as its shared memory counts them. None when
/// that cannot be told: the last ones could be missing and nothing would say so.
fn uncommitted(source: &Path) -> Result<Option<i64>> {
    let mut header = Vec::new();
    match File::open(sidecar(source, "-shm")) {
        Ok(file) => file.take(136).read_to_end(&mut header)?,
        // That file is gone after an orderly stop, and in a copy of only the database and its WAL.
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            return committed(source);
        }
        Err(error) => return Err(error.into()),
    };
    // Two copies of the index header, then how many frames the database already has.
    if header.len() < 136 || header[..48] != header[48..96] || header[12] == 0 {
        return Ok(None);
    }
    let number = |at: usize| {
        u32::from_ne_bytes([header[at], header[at + 1], header[at + 2], header[at + 3]])
    };
    let (frames, moved) = (number(16), number(96));
    Ok(match frames.cmp(&moved) {
        std::cmp::Ordering::Greater => Some(frames.into()),
        std::cmp::Ordering::Equal => Some(0),
        std::cmp::Ordering::Less => None,
    })
}

/// The frame that ends the last commit the WAL itself speaks of; SQLite must find as many. What follows it is an
/// unfinished transaction, or left of an earlier round under another salt. None when the WAL was cut or has no header.
fn committed(source: &Path) -> Result<Option<i64>> {
    let mut file = match File::open(sidecar(source, "-wal")) {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(Some(0)),
        Err(error) => return Err(error.into()),
    };
    let size = file.metadata()?.len();
    if size == 0 {
        return Ok(Some(0));
    }
    let mut header = [0u8; 32];
    if size < 32 {
        return Ok(None);
    }
    file.read_exact(&mut header)?;
    let page = u32::from_be_bytes([header[8], header[9], header[10], header[11]]);
    let step = 24 + u64::from(page);
    if header[..3] != [0x37, 0x7f, 0x06]
        || !matches!(header[3], 0x82 | 0x83)
        || page < 512
        || !(size - 32).is_multiple_of(step)
    {
        return Ok(None);
    }
    let mut last = 0;
    for number in 1..=(size - 32) / step {
        let mut frame = [0u8; 24];
        file.seek(SeekFrom::Start(32 + (number - 1) * step))?;
        file.read_exact(&mut frame)?;
        if frame[8..16] != header[16..24] {
            break;
        }
        if frame[4..8] != [0; 4] {
            last = i64::try_from(number)?;
        }
    }
    Ok(Some(last))
}

/// Whether a transaction was cut off in the middle. SQLite leaves an empty journal, or one with an empty header,
/// after one that ended.
fn interrupted(source: &Path) -> Result<bool> {
    let mut first = [0u8; 1];
    match File::open(sidecar(source, "-journal")) {
        Ok(mut file) => Ok(file.read(&mut first)? == 1 && first[0] != 0),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error.into()),
    }
}

/// Whether the Python database, with its WAL in it, is still the one a receipt speaks of: false when it is the same
/// file, true when the previous image has only opened it or brought its schema up to date, none when a person, a
/// message, a memory, a skill or a task in it is another.
async fn compared(data: &Path, source: &Path, receipt: &Value) -> Result<Option<bool>> {
    let operation = Operation::begin(data)?;
    let read: Result<_> = async {
        let copy = snapshot(&operation, source).await?;
        if receipt["source_sha256"] == handoff::raw_digest(&copy)?.as_str() {
            return Ok(Some(false));
        }
        let taken = &receipt["taken"];
        Ok(
            (taken.is_object() && live::taken(&copy, Some(&taken["columns"])).await? == *taken)
                .then_some(true),
        )
    }
    .await;
    operation.clean()?;
    read
}

/// Copy the database into the operation's own directory, bring the WAL into the copy and check the
/// whole of it. The copy holds every message, so it never outlives the run.
async fn snapshot(operation: &Operation, source: &Path) -> Result<PathBuf> {
    if interrupted(source)? {
        return Err(crate::refused(
            "data/yuki.db has an unfinished transaction (yuki.db-journal); start and stop the previous image once",
        ));
    }
    let Some(expected) = uncommitted(source)? else {
        return Err(crate::refused(
            "data/yuki.db-shm or data/yuki.db-wal is damaged, so nothing says whether the last messages of the previous image are there; \
             put both back beside data/yuki.db, or start and stop the previous image once",
        ));
    };
    let directory = operation.work();
    let copy = directory.join("source.sqlite");
    for suffix in ["", "-wal"] {
        let from = sidecar(source, suffix);
        if from.try_exists()? {
            let to = sidecar(&copy, suffix);
            fs::copy(from, &to)?;
            // The original can be a read-only one, or one that others read.
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                fs::set_permissions(&to, fs::Permissions::from_mode(0o600))?;
            }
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

/// The name a file has while it is written, by one run and no other.
fn staged(name: &str, id: &str) -> String {
    format!(".{}.{id}", name.trim_start_matches('.'))
}

/// Write private files of one run, whole and in the given order.
fn publish(directory: &Path, id: &str, files: &[(&str, &[u8])]) -> Result<()> {
    let root = Root::open(directory)?;
    for (name, bytes) in files {
        let staged = staged(name, id);
        // Left by this same run, when it was killed: nobody else knows its id.
        root.unlink(&staged)?;
        root.stage(&staged, bytes)?;
        root.replace(&staged, name)?;
    }
    Ok(())
}

/// The names an earlier conversion wrote down, or None where it left nothing out. Any other file of this name is
/// somebody's own.
fn noted(data: &Path) -> Result<Option<Vec<String>>> {
    #[derive(serde::Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Noted {
        left_out: Vec<String>,
        #[serde(default, rename = "operation")]
        _operation: String,
    }
    let Some(bytes) = optional(&data.join(LEFT_OUT))? else {
        return Ok(None);
    };
    let noted: Noted = serde_json::from_slice(&bytes).map_err(|_| {
        crate::refused(format!(
            "data/{LEFT_OUT} is not a list this upgrade wrote, so it stays as it is and nothing was changed; \
             move it away and run this again"
        ))
    })?;
    Ok(Some(noted.left_out))
}

/// The same where no conversion is due: somebody's own file is then in nobody's way.
fn listed(data: &Path) -> Vec<String> {
    noted(data).ok().flatten().unwrap_or_default()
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
    fn convert(&self) -> Result<deployment::Converted> {
        deployment::convert(&self.source).map_err(|error| {
            crate::refused(self.unnamed(&format!(
                "the model file MODEL_PROFILES_FILE names: {}",
                crate::said(&*error)
            )))
        })
    }
    /// Whether the installed file and its keys are the ones of this mark.
    fn holds(&self, mark: &Value) -> Result<bool> {
        let digest = |name: &str| -> Result<Option<String>> {
            Ok(optional(&self.directory.join(name))?.map(|bytes| deployment::digest(&bytes)))
        };
        Ok(json!([digest(MODEL_FILE)?, digest(deployment::SECRETS)?])
            == json!([mark["configuration"], mark["secrets"]]))
    }
    /// Finish or undo what a killed conversion began, by the record it wrote first. Only its own files go.
    fn recover(&self) -> Result<()> {
        let Some(bytes) = optional(&self.directory.join(CONVERSION))? else {
            return Ok(());
        };
        let record: Value = serde_json::from_slice(&bytes).unwrap_or_default();
        let Some(id) = record["operation"]
            .as_str()
            .filter(|id| !id.is_empty() && !id.contains(['/', '\\']))
        else {
            return Err(crate::refused(format!(
                "{MODELS}/{CONVERSION} is damaged; move it away and run this again"
            )));
        };
        let root = Root::open(&self.directory)?;
        for name in [MODEL_FILE, deployment::SECRETS] {
            root.unlink(&staged(name, id))?;
        }
        if self.target().try_exists()? {
            if !self.holds(&record["mark"])? {
                return Err(crate::refused(format!(
                    "{MODELS}/{MODEL_FILE}, or {} beside it, is not what an interrupted conversion made; \
                     put the keys back, or move both files and {CONVERSION} away, and run this again",
                    deployment::SECRETS
                )));
            }
        } else if record["keys_were_there"] == false
            && let Some(keys) = optional(&self.directory.join(deployment::SECRETS))?
            && record["mark"]["secrets"] == deployment::digest(&keys).as_str()
        {
            root.unlink(deployment::SECRETS)?;
        }
        root.unlink(CONVERSION)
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
        let converted = self.convert()?;
        converted.fits(&self.source, &self.directory)?;
        Ok(Some(converted))
    }
    /// Convert and install the file unless its new form is there; what that left out, also when an earlier run did
    /// it. The names are written in `data` first: once the new form is there, nobody can tell them any more.
    fn bring(&self, data: &Path) -> Result<Vec<String>> {
        self.recover()?;
        let Some(converted) = self.converted()? else {
            return Ok(listed(data));
        };
        let earlier = noted(data)?;
        let id = crate::host::personal::credentials::random::<24>()?;
        // A list of an earlier conversion would otherwise be taken for the one of this.
        if !converted.left_out.is_empty() || earlier.is_some() {
            let names = json!({"operation":id,"left_out":converted.left_out});
            let names = serde_json::to_vec_pretty(&names)?;
            publish(data, &id, &[(LEFT_OUT, names.as_slice())])?;
        }
        self.install(&converted, &id)?;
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
    fn install(&self, converted: &deployment::Converted, id: &str) -> Result<()> {
        fs::create_dir_all(&self.directory)?;
        converted.fits(&self.source, &self.directory)?;
        let mark = converted.mark();
        let there = self.directory.join(deployment::SECRETS).try_exists()?;
        let record = json!({"operation":id,"mark":mark,"keys_were_there":there});
        // It has digests and no key, so a staged one need not be found again.
        let record = serde_json::to_vec(&record)?;
        publish(&self.directory, id, &[(CONVERSION, record.as_slice())])?;
        let mut files = Vec::new();
        if let Some(secrets) = &converted.secrets {
            files.push((deployment::SECRETS, secrets.as_slice()));
        }
        // The Host opens this one, so it is there only when both are.
        files.push((MODEL_FILE, converted.configuration.as_slice()));
        publish(&self.directory, id, &files)?;
        if !self.holds(&mark)? {
            return Err(crate::refused(format!(
                "{MODELS} was written while the model file was converted; run this again"
            )));
        }
        Root::open(&self.directory)?.unlink(CONVERSION)
    }
}

/// Whether nothing of a store an upgrade filled has run yet.
pub(crate) const UNOPENED: &str =
    "SELECT EXISTS(SELECT 1 FROM upgrade_imports WHERE opened IS NULL)";

/// Settle what only the first start of the Host can: this store was made earlier, perhaps days ago, and nothing in
/// it ran in between. Whatever fell due is over, and is not caught up on. A start that fails before anything ran
/// is not the first one, so the next settles again.
pub(crate) async fn settle_first(db: &mut SqliteConnection) -> Result<()> {
    let mut tx = db.begin().await?;
    let first: bool = sqlx::query_scalar(UNOPENED).fetch_one(&mut *tx).await?;
    if first {
        let clock = live::now();
        live::overdue(&mut tx, clock).await?;
        crate::memory::upkeep::reached(&mut tx, &[], &[], clock).await?;
    }
    tx.commit().await?;
    Ok(())
}

/// Tasks and night work are about to run, in this transaction or right after it. From here on what falls due while
/// the Host is down is the Host's own, and is caught up on like any other.
pub(crate) async fn opened(db: &mut SqliteConnection) -> Result<()> {
    sqlx::query("UPDATE upgrade_imports SET opened=? WHERE opened IS NULL")
        .bind(live::now())
        .execute(db)
        .await?;
    Ok(())
}

/// The store an upgrade fills, and what is written into it to tell it from any other.
pub(crate) struct Mark<'a> {
    pub operation: &'a str,
    pub source_sha256: &'a str,
    /// False when the database can only be kept as history.
    pub carried: bool,
    pub accepted: bool,
}

/// Say which file of the data directory has the names of what was left out, if there are any.
fn name_file(report: &mut Value, file: &str) {
    if report["left_out"]
        .as_array()
        .is_some_and(|names| !names.is_empty())
    {
        report["left_out_in"] = json!(format!("data/{file}"));
    }
}

/// No Python database is here. One that was set up and never started has only a model file for a new form.
fn nothing_there(data: &Path, models: &Models) -> Result<Value> {
    let mut left_out = Vec::new();
    if deployment::needed(&models.source) {
        left_out = models.bring(data)?;
    }
    let mut report = json!({"status":"no_python_database","left_out":left_out});
    name_file(&mut report, LEFT_OUT);
    Ok(report)
}

/// One order for everything that writes here: the directory's lock, the Python Bot's lock, and only then what
/// the files say. Both are held to the end.
pub async fn run(data: &Path, options: Options) -> Result<Value> {
    let root = options.deployment_root.canonicalize()?;
    let models = Models::of(&root);
    // The lock is in the data directory, so one that is to be set up is made first. Two runs that both saw none
    // would otherwise convert the same model file.
    if !data.try_exists()? {
        if !deployment::needed(&models.source) {
            return nothing_there(data, &models);
        }
        match fs::create_dir(data) {
            Err(error) if error.kind() != io::ErrorKind::AlreadyExists => return Err(error.into()),
            _ => {}
        }
    }
    let Some(owner) = Owner::vacant(data)? else {
        return Ok(json!({"status":BUSY}));
    };
    let data = owner.data.as_path();
    let source = data.join(SOURCE);
    // A deployment that was set up and never started has the file from now on, so that no Bot starts beside this.
    let expected = receipt(data)?.is_some()
        || !data.join(CORE).try_exists()? && deployment::needed(&models.source);
    let lock = python(&source, expected)?;
    let receipt = receipt(data)?;
    let running = matches!(lock, Python::Runs);
    let (mut unfinished, left): (Vec<_>, Vec<_>) = Operation::all(data)?
        .into_iter()
        .partition(|operation| operation.record.is_some());
    if unfinished.len() > 1 {
        return Err(crate::refused(format!(
            "two unfinished upgrades are here, data/{} and data/{}; move the one away that does not belong to this directory",
            unfinished[0].name(),
            unfinished[1].name()
        )));
    }
    let unfinished = unfinished.pop();
    if receipt.is_some() || unfinished.is_some() {
        if running {
            return Ok(json!({"status":WAITING}));
        }
        return finished(data, &source, receipt, unfinished, &left, &models).await;
    }
    let before = state(&source)?;
    let present = data.join(CORE).try_exists()?;
    if present || before.is_null() {
        if running {
            return Ok(json!({"status":WAITING}));
        }
        unmarked(data).await?;
        for killed in &left {
            killed.clean()?;
        }
        if present {
            // A Host already owned this directory, and did not get there by an upgrade.
            return Ok(json!({"status":"host_present"}));
        }
        return nothing_there(data, &models);
    }
    let accepted = env::var(ACCEPT).is_ok_and(|value| {
        ["yes", "true", "1"].contains(&value.trim().to_ascii_lowercase().as_str())
    });
    let mut refused = Vec::new();
    if !running {
        models.recover()?;
    }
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
    if leftover_wal(&data.join(CORE)) {
        refused.push(
            "data/core.sqlite-wal is there without the store it belongs to; move it to that store"
                .into(),
        );
    }
    if running {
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
        return Ok(json!({"status":WAITING,"left_out":left_out}));
    }
    let _legacy = crate::cutover::writer_guard(data)?;
    for killed in &left {
        killed.clean()?;
    }
    let mut operation = Operation::begin(data)?;
    let taking = Taking {
        source: &source,
        before: &before,
        converted: converted.as_ref(),
        accepted,
    };
    let made = match taking.carry(&operation, refused).await {
        Ok(record) => operation.keep(record),
        Err(error) => Err(error),
    };
    if let Err(error) = made {
        operation.clean()?;
        return Err(error);
    }
    let mut report = operation.place(&source, &models).await?;
    report["status"] = json!("complete");
    name_file(&mut report, RECEIPT);
    Ok(report)
}

/// A takeover that is over, but perhaps for its last steps. Nothing is taken over again: the stores are
/// the ones the receipt speaks of, and the Python database is still the one they were made from.
async fn finished(
    data: &Path,
    source: &Path,
    receipt: Option<Value>,
    unfinished: Option<Operation>,
    left: &[Operation],
    models: &Models,
) -> Result<Value> {
    let mut receipt = match (receipt, unfinished) {
        (Some(receipt), None) => receipt,
        (Some(receipt), Some(operation)) => {
            if receipt["operation"] != operation.id.as_str() {
                return operation.refuse(&format!("data/{RECEIPT} is of another upgrade"));
            }
            // Killed after its receipt, before it had removed the rest.
            stores(data, &receipt).await?;
            operation.clean()?;
            receipt
        }
        (None, Some(operation)) => operation.place(source, models).await?,
        (None, None) => return Err("no upgrade to finish".into()),
    };
    stores(data, &receipt).await?;
    for killed in left {
        killed.clean()?;
    }
    let now = state(source)?;
    let mut touched = false;
    if !now.is_null() && receipt["source"] != now {
        touched = compared(data, source, &receipt).await?.ok_or_else(|| {
            crate::refused(format!(
                "data/yuki.db has changed since it was taken over, which happens once; nothing was changed. \
                 Put the data/yuki.db back that was taken over, or, {}",
                start_over("")
            ))
        })?;
        if state(source)? != now {
            return Err(crate::refused(
                "data/yuki.db changed while it was read; stop whatever writes it",
            ));
        }
        // The same people, messages and memories in a file of another age.
        receipt["source"] = now;
        let id = receipt["operation"]
            .as_str()
            .ok_or("a receipt without an id")?;
        publish(
            data,
            id,
            &[(RECEIPT, serde_json::to_vec(&receipt)?.as_slice())],
        )?;
    }
    models.recover()?;
    // The list of a conversion that had no database is of the file that is there; else the receipt has the names.
    let brought = !models.target().try_exists()?;
    let names = if brought {
        models.bring(data)?
    } else {
        listed(data)
    };
    let mut report = json!({"status":"complete","replayed":true,"left_out":names});
    if brought || !names.is_empty() {
        name_file(&mut report, LEFT_OUT);
    } else {
        report["left_out"] = json!(receipt["left_out"].as_array().cloned().unwrap_or_default());
        name_file(&mut report, RECEIPT);
    }
    if touched {
        report["the_previous_image_opened_its_database_again"] = json!(true);
    }
    Ok(report)
}

/// A receipt counts only beside the two stores it was written for.
async fn stores(data: &Path, receipt: &Value) -> Result<()> {
    let refuse = |name: &str, what: &str| {
        Err(crate::refused(format!(
            "data/{name} {what}; put the one back that belongs to data/{RECEIPT}, or, {}",
            start_over("")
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
    // A later `import-history` may have gone on from it, and leaves this mark.
    if !handoff::takeover(&data.join(HISTORY))
        .await
        .is_some_and(|takeover| {
            json!([takeover.operation, takeover.source_sha256]) == mark
                && takeover.live == (receipt["imported"] == true)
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

    /// Make both stores and the model file beside the copy, whole and checked, and the record that describes them.
    async fn carry(&self, operation: &Operation, refused: Vec<String>) -> Result<Value> {
        let (copy, found, whole) = self.examine(operation, refused).await?;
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
        let taken = live::taken(&copy, None).await?;
        let history =
            handoff::import_upgrade(&work.join(HISTORY), copy, found.last_event, &mark).await?;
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
        let mut models = Value::Null;
        if let Some(converted) = self.converted {
            left_out.clone_from(&converted.left_out);
            models = converted.mark();
        }
        let only_there: BTreeMap<_, _> = found
            .rows
            .iter()
            .filter(|(name, _)| !handoff::reads(name))
            .collect();
        let receipt = json!({"version":3,"operation":operation.id,"source_sha256":digest,"imported":carried,"live":memory,
            "source":self.before,"taken":taken,"revision":found.revision,"character":found.character,"history":history,
            "only_in_python_database":only_there,"model_profiles":format!("{MODELS}/{MODEL_FILE}"),"left_out":left_out});
        Ok(
            json!({"operation":operation.id,"source_sha256":digest,"models":models,"receipt":receipt}),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const FOUR: &str = r#"schema_version = 3
[profiles.only]
provider = "openai_compatible"
protocol = "chat_completions"
base_url = "http://127.0.0.1:12001/v1"
api_key_env = ""
model = "main"
timeout_seconds = 600.0
max_retries = 2
default_temperature = 0.7
default_max_output_tokens = 32768
capabilities = ["tools"]
[routes]
chat_agent = "only"
memory_self_reflection = "only"
memory_dream = "only"
plugin_agent_session = "only"
"#;

    #[tokio::test]
    async fn a_model_file_without_a_data_directory_is_converted_under_the_lock() {
        let folder = format!("yuki-upgrade-lock-{}", std::process::id());
        let root = env::temp_dir().join(folder);
        fs::create_dir_all(root.join("webui-config")).unwrap();
        let data = root.join("data");
        let run = || {
            let options = Options {
                deployment_root: root.clone(),
            };
            super::run(&data, options)
        };
        // Nothing to convert: nothing is made.
        assert_eq!(run().await.unwrap()["status"], "no_python_database");
        assert!(!data.exists());
        fs::write(root.join("webui-config").join(MODEL_FILE), FOUR).unwrap();
        assert_eq!(run().await.unwrap()["status"], "no_python_database");
        assert!(root.join(MODELS).join(MODEL_FILE).is_file());
        // The second of two runs finds the lock of the first where that one had no data directory either.
        assert!(data.join(".owner.lock").is_file());
        let held = Owner::vacant(&data).unwrap().unwrap();
        assert_eq!(run().await.unwrap()["status"], BUSY);
        drop(held);
        fs::remove_dir_all(root).unwrap();
    }

    #[tokio::test]
    async fn the_names_of_what_was_left_out_are_told_again_and_overwrite_no_file() {
        let folder = format!("yuki-upgrade-names-{}", std::process::id());
        let root = env::temp_dir().join(folder);
        fs::create_dir_all(root.join("webui-config")).unwrap();
        let data = root.join("data");
        let run = || {
            let options = Options {
                deployment_root: root.clone(),
            };
            super::run(&data, options)
        };
        // A list of what was left out that is not one is somebody's file. So is one beside it.
        fs::write(
            root.join("webui-config").join(MODEL_FILE),
            FOUR.replace("[\"tools\"]", "[\"tools\", \"video_input\"]"),
        )
        .unwrap();
        fs::create_dir_all(&data).unwrap();
        let beside = data.join(format!(".{LEFT_OUT}.new"));
        for path in [&data.join(LEFT_OUT), &beside] {
            fs::write(path, "mine").unwrap();
        }
        assert!(run().await.is_err());
        assert_eq!(fs::read(data.join(LEFT_OUT)).unwrap(), b"mine");
        assert!(!root.join(MODELS).join(MODEL_FILE).exists());
        fs::remove_file(data.join(LEFT_OUT)).unwrap();
        for _ in 0..2 {
            let report = run().await.unwrap();
            assert_eq!(report["status"], "no_python_database");
            assert_eq!(report["left_out"].as_array().unwrap().len(), 1);
            assert_eq!(report["left_out_in"], format!("data/{LEFT_OUT}"));
        }
        assert_eq!(fs::read(beside).unwrap(), b"mine");
        assert!(root.join(MODELS).join(MODEL_FILE).is_file());
        fs::remove_dir_all(root).unwrap();
    }
}
