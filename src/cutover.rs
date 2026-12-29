//! The stopped deployment supplies a SHA-256 inventory of one isolated restore
//! point. Preserve the raw WAL and SHM. Only checkpoint a second, private copy.
use crate::handoff::raw_digest as hash;
use crate::{Result, config::Owner, handoff};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{Connection, SqliteConnection, sqlite::SqliteConnectOptions};
use std::{
    collections::BTreeMap,
    fs::{self, File, OpenOptions},
    io::{self, Write},
    path::{Path, PathBuf},
};

#[derive(clap::Subcommand)]
pub enum Command {
    /// Read a stopped source inventory. No runtime can start until explicitly activated.
    Prepare {
        #[arg(long)]
        manifest: PathBuf,
        /// Abort an offline migration that misses the maintenance window.
        #[arg(long, default_value_t = 120)]
        timeout_seconds: u64,
    },
    Activate,
    /// Retire this target without overwriting either database.
    Rollback {
        /// Highest original Alembic revision the returning reader supports.
        #[arg(long)]
        reader: u32,
    },
    /// Reconcile and retain current writes instead of restoring over them.
    Inspect,
}

type Inventory = BTreeMap<String, String>;

#[derive(Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Plan {
    root: PathBuf,
    database: String,
    watermark: i64,
    files: Inventory,
    forgotten: Vec<String>,
}

#[derive(Serialize, Deserialize)]
struct Barrier {
    plan: Plan,
    revision: u32,
    target: Inventory,
}

fn inventory(root: &Path, ignore: &[&str]) -> Result<Inventory> {
    let mut files = Inventory::new();
    let mut pending = vec![root.to_owned()];
    while let Some(directory) = pending.pop() {
        for entry in fs::read_dir(directory)? {
            let entry = entry?;
            let path = entry.path();
            let name = path.strip_prefix(root)?.to_str().ok_or("non-UTF8 input")?;
            if ignore.contains(&name) {
                continue;
            }
            let kind = entry.file_type()?;
            if kind.is_dir() {
                pending.push(path);
            } else if kind.is_file() {
                files.insert(name.to_owned(), hash(&path)?);
            } else {
                return Err("cutover refuses links and special files".into());
            }
        }
    }
    Ok(files)
}

fn target(data: &Path) -> Result<Inventory> {
    inventory(data, &[".owner.lock", ".cutover"])
}

fn sync(directory: &Path) -> Result<()> {
    #[cfg(unix)]
    File::open(directory)?.sync_all()?;
    #[cfg(not(unix))]
    let _ = directory;
    Ok(())
}

impl Plan {
    fn verify(&self) -> Result<()> {
        let ignored = format!("{}.application.lock", self.database);
        if self.files != inventory(&self.root, &[&ignored])? {
            return Err("stopped source inventory changed or WAL missing".into());
        }
        Ok(())
    }

    fn lock(&self, data: &Path) -> Result<File> {
        if !self.root.is_absolute()
            || self.root.canonicalize()? != self.root
            || self.root.starts_with(data)
            || data.starts_with(&self.root)
            || Path::new(&self.database).file_name() != Some(self.database.as_ref())
            || self.watermark < 0
        {
            return Err("invalid source or overlapping deployments".into());
        }
        for required in [
            &self.database[..],
            "core.lock",
            "extensions.lock",
            "desktop.lock",
            ".env",
            "plugins.lock",
            "environment.lock",
            "volumes.lock",
        ] {
            if !self.files.contains_key(required) {
                return Err(format!("missing stopped input: {required}").into());
            }
        }
        if self
            .files
            .contains_key(&format!("{}-journal", self.database))
        {
            return Err("unresolved rollback journal".into());
        }
        // Same path and OS lock as Yuki's SQLiteApplicationLock. Never unlink
        // or replace its inode. An old process that started first wins the race.
        let path = self
            .root
            .join(format!("{}.application.lock", self.database));
        if path.try_exists()? && !path.symlink_metadata()?.is_file() {
            return Err("invalid original Application lock".into());
        }
        let guard = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(path)?;
        guard
            .try_lock()
            .map_err(|_| "original writer is still active")?;
        self.verify()?;
        Ok(guard)
    }
}

fn barrier(dir: &Path, name: &str) -> Result<Barrier> {
    Ok(serde_json::from_slice(&fs::read(dir.join(name))?)?)
}

pub fn writer_guard(data: &Path) -> Result<Option<File>> {
    let dir = data.join(".cutover");
    if !dir.try_exists()? {
        return Ok(None);
    }
    if !dir.join("active").is_file() {
        return Err("cutover has not granted this writer".into());
    }
    Ok(Some(barrier(&dir, "active")?.plan.lock(data)?))
}

// 704dd0b scripts/verify_work_backup.py: a valid SQLite image is not a complete
// backup if a live protocol reference or tool result has lost its owned bytes.
async fn evidence(db: &mut SqliteConnection, raw: &Path, plan: &Plan) -> Result<()> {
    let tables: Vec<String> =
        sqlx::query_scalar("SELECT name FROM sqlite_schema WHERE type='table'")
            .fetch_all(&mut *db)
            .await?;
    let check = |name: String, size: i64, digest: Option<&str>| -> Result<()> {
        let expected = plan.files.get(&name).ok_or("owned backup input missing")?;
        if digest.is_some_and(|value| value != expected)
            || raw.join(name).metadata()?.len() != u64::try_from(size)?
        {
            return Err("owned backup input is corrupt".into());
        }
        Ok(())
    };
    if tables.iter().any(|name| name == "runtime_protocol_refs") {
        let objects: Vec<(String, Option<i64>)> = sqlx::query_as(
            "SELECT DISTINCT r.sha256,o.byte_size FROM runtime_protocol_refs r
             LEFT JOIN runtime_protocol_objects o ON o.sha256=r.sha256 AND o.deleting=0",
        )
        .fetch_all(&mut *db)
        .await?;
        for (key, size) in objects {
            if key.len() != 64 || !key.bytes().all(|b| b.is_ascii_hexdigit()) {
                return Err("invalid protocol object address".into());
            }
            check(
                format!("work-protocol/{}/{}", &key[..2], &key[2..]),
                size.ok_or("lost protocol object")?,
                Some(&key),
            )?;
        }
    }
    if tables.iter().any(|name| name == "tool_artifacts")
        && sqlx::query("SELECT 1 FROM pragma_table_info('tool_artifacts') WHERE name='sha256'")
            .fetch_optional(&mut *db)
            .await?
            .is_some()
    {
        let artifacts: Vec<(String, i64, Option<String>)> = sqlx::query_as(
            "SELECT relative_path,byte_size,sha256 FROM tool_artifacts WHERE deleting=0",
        )
        .fetch_all(&mut *db)
        .await?;
        for (name, size, digest) in artifacts {
            check(format!("tool_artifacts/{name}"), size, digest.as_deref())?;
        }
    }
    Ok(())
}

async fn reconcile(path: &Path, raw: &Path, plan: &Plan) -> Result<u32> {
    let options = SqliteConnectOptions::new()
        .filename(path)
        .pragma("trusted_schema", "OFF");
    let mut db = SqliteConnection::connect_with(&options).await?;
    let result: Result<u32> = async {
        let (busy, _, _): (i64, i64, i64) = sqlx::query_as("PRAGMA wal_checkpoint(TRUNCATE)")
            .fetch_one(&mut db)
            .await?;
        let mode: String = sqlx::query_scalar("PRAGMA journal_mode=DELETE")
            .fetch_one(&mut db)
            .await?;
        let integrity: Vec<String> = sqlx::query_scalar("PRAGMA integrity_check")
            .fetch_all(&mut db)
            .await?;
        if busy != 0
            || mode != "delete"
            || integrity != ["ok"]
            || sqlx::query("PRAGMA foreign_key_check")
                .fetch_optional(&mut db)
                .await?
                .is_some()
        {
            return Err("checkpoint, integrity or foreign key verification failed".into());
        }
        let last: i64 = sqlx::query_scalar("SELECT coalesce(max(id),0) FROM chat_events")
            .fetch_one(&mut db)
            .await?;
        if last != plan.watermark {
            return Err("last committed event does not match cutover watermark".into());
        }
        evidence(&mut db, raw, plan).await?;
        let revision: String = sqlx::query_scalar("SELECT version_num FROM alembic_version")
            .fetch_one(&mut db)
            .await?;
        Ok(revision.parse()?)
    }
    .await;
    db.close().await?;
    result
}

async fn prepare(owner: &Owner, dir: &Path, plan: Plan) -> Result<Value> {
    let _legacy = plan.lock(&owner.data)?;
    for phase in ["prepared", "active"] {
        if dir.join(phase).is_file() {
            let state = barrier(dir, phase)?;
            if plan != state.plan || inventory(&dir.join("original"), &[])? != plan.files {
                return Err("different or incomplete restore point".into());
            }
            return Ok(json!({"status":phase, "replayed":true, "watermark":plan.watermark}));
        }
    }
    if !owner.data.join("core.sqlite").is_file() {
        return Err("initialize the new owner first".into());
    }
    crate::config::Config::read(&owner.data)?;
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    // A crash before the final rename leaves a fenced target, never a live partial import.
    builder.create(dir)?;
    sync(&owner.data)?;
    let raw = dir.join("original");
    for (name, digest) in &plan.files {
        let to = raw.join(name);
        fs::create_dir_all(to.parent().ok_or("invalid source path")?)?;
        fs::copy(plan.root.join(name), &to)?;
        File::open(&to)?.sync_all()?;
        if hash(&to)? != *digest {
            return Err("backup changed while copying".into());
        }
        sync(to.parent().ok_or("invalid backup path")?)?;
    }
    for suffix in ["", "-wal", "-shm"] {
        let name = format!("{}{suffix}", plan.database);
        if plan.files.contains_key(&name) {
            let to = dir.join(format!("snapshot.sqlite{suffix}"));
            io::copy(&mut File::open(raw.join(name))?, &mut File::create(to)?)?;
        }
    }
    let snapshot = dir.join("snapshot.sqlite");
    let revision = reconcile(&snapshot, &raw, &plan).await?;
    let report =
        handoff::import_cutover(owner, snapshot, plan.watermark, plan.forgotten.clone()).await?;
    plan.verify()?;
    let state = Barrier {
        plan,
        revision,
        target: target(&owner.data)?,
    };
    let mut file = File::create_new(dir.join("pending"))?;
    file.write_all(&serde_json::to_vec(&state)?)?;
    file.sync_all()?;
    fs::rename(dir.join("pending"), dir.join("prepared"))?;
    sync(dir)?;
    Ok(json!({"status":"prepared", "import":report}))
}

pub async fn run(data: &Path, command: Command) -> Result<Value> {
    let owner = Owner::lock_directory(data)?;
    let dir = owner.data.join(".cutover");
    if let Command::Prepare {
        manifest,
        timeout_seconds,
    } = command
    {
        let plan = serde_json::from_slice(&fs::read(manifest)?)?;
        if timeout_seconds == 0 {
            return Err("cutover window expired".into());
        }
        return tokio::time::timeout(
            std::time::Duration::from_secs(timeout_seconds),
            prepare(&owner, &dir, plan),
        )
        .await
        .map_err(|_| "cutover window expired, preserve original and quarantine partial target")?;
    }
    let current = if dir.join("active").is_file() {
        "active"
    } else {
        "prepared"
    };
    let state = barrier(&dir, current)?;
    let _legacy = state.plan.lock(&owner.data)?;
    let now = target(&owner.data)?;
    let changed = now != state.target;
    if matches!(command, Command::Inspect) {
        return Ok(
            json!({"status":current, "changed":changed, "watermark":state.plan.watermark,
            "revision":state.revision, "retain_current":changed, "dispatch_enabled":false}),
        );
    }
    if changed {
        return Err("target changed: preserve deltas and reconcile original operation keys".into());
    }
    if inventory(&dir.join("original"), &[])? != state.plan.files {
        return Err("incomplete restore point".into());
    }
    let next = match command {
        Command::Activate if current == "active" => return Ok(json!({"status":"active"})),
        Command::Activate => "active",
        Command::Rollback { reader } if reader >= state.revision => "retired",
        Command::Rollback { .. } => {
            return Err("reader cannot preserve current authorizations".into());
        }
        _ => unreachable!(),
    };
    fs::rename(dir.join(current), dir.join(next))?;
    sync(&dir)?;
    Ok(json!({"status":next, "watermark":state.plan.watermark}))
}
