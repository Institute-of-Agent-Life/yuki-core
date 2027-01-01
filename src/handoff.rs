//! Import a stopped Yuki snapshot into a separate history database. The live
//! scheduler, authority tables and tool dispatcher never read this file.
mod classify;
mod tables;

use crate::{Result, config::Owner};
use futures_util::TryStreamExt;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Connection, Row, SqliteConnection, sqlite::SqliteConnectOptions};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::Read,
    path::{Path, PathBuf},
};

#[derive(clap::Args)]
pub struct Options {
    #[arg(long)]
    snapshot: PathBuf,
    /// SHA-256 from the original owner's stopped, checkpointed snapshot.
    #[arg(long)]
    sha256: String,
    #[arg(long)]
    watermark: i64,
    /// Permanent canonical Person IDs withheld by the erasure ledger.
    #[arg(long)]
    forgotten: Vec<String>,
}

fn digest(path: &Path) -> Result<String> {
    for suffix in ["-wal", "-journal", "-shm"] {
        let mut sibling = path.as_os_str().to_owned();
        sibling.push(suffix);
        if Path::new(&sibling).try_exists()? {
            return Err("checkpoint the stopped source first".into());
        }
    }
    raw_digest(path)
}

pub(crate) fn raw_digest(path: &Path) -> Result<String> {
    let mut file = fs::File::open(path)?;
    let mut digest = Sha256::new();
    let mut block = [0u8; 65536];
    loop {
        let n = file.read(&mut block)?;
        if n == 0 {
            break;
        }
        digest.update(&block[..n]);
    }
    Ok(format!("{:x}", digest.finalize()))
}

async fn ordinary(db: &mut SqliteConnection, name: &str) -> Result<bool> {
    let sql: Option<String> =
        sqlx::query_scalar("SELECT sql FROM sqlite_schema WHERE type='table' AND name=?")
            .bind(name)
            .fetch_optional(db)
            .await?;
    match sql {
        Some(s) if s.to_ascii_uppercase().starts_with("CREATE TABLE ") => Ok(true),
        Some(_) => Err("virtual source tables are not admissible".into()),
        None => Ok(false),
    }
}

async fn select(db: &mut SqliteConnection, spec: &tables::Table, live: bool) -> Result<String> {
    let fields: Vec<String> = sqlx::query_scalar("SELECT name FROM pragma_table_info(?)")
        .bind(spec.name)
        .fetch_all(db)
        .await?;
    let columns = spec
        .fields
        .split_whitespace()
        .filter(|f| fields.iter().any(|n| n.as_str() == *f))
        .filter(|f| !(live && tables::WORDS.contains(f)))
        .map(|f| format!("'{f}',\"{f}\""))
        .collect::<Vec<_>>();
    for name in std::iter::once(spec.key).chain(spec.identities().split_whitespace()) {
        if !fields.iter().any(|n| n == name) {
            return Err(format!("incomplete identity mapping for {}", spec.name).into());
        }
    }
    // Only identifiers declared in tables.rs reach this statement.
    Ok(format!(
        "SELECT json_object({}) AS projection FROM \"{}\" ORDER BY \"{}\"",
        columns.join(","),
        spec.name,
        spec.key
    ))
}

pub async fn run(data: &Path, options: Options) -> Result<Value> {
    let owner = Owner::acquire(data)?;
    crate::upgrade::whole(&owner.data).await?;
    import_locked(
        &owner.data.join("handoff.sqlite"),
        options,
        Origin::Snapshot,
        None,
    )
    .await
}

/// Which snapshot an import reads, and what may follow an earlier one.
#[derive(Clone, Copy, PartialEq)]
enum Origin {
    /// A file outside the data directory. An older or conflicting one is refused.
    Snapshot,
    /// The same rule, for the copy a cutover keeps in the data directory.
    Cutover,
    /// The settled copy of the Python database an upgrade reads, whole.
    Upgrade,
    /// The same, when the Host's own store took its people, chats and memories. Only work, payments and
    /// deliveries stay here, and without a word anybody wrote: a later forget has nothing to find.
    Live,
}

/// Whether an imported table's rows are read, so that a report can name the others.
pub(crate) fn reads(table: &str) -> bool {
    tables::ALL.iter().any(|known| known.name == table)
}

/// A source revision the importer has a mapping for.
pub(crate) fn supported(revision: &str) -> bool {
    revision
        .parse::<u32>()
        .is_ok_and(|number| (157..=187).contains(&number) && revision == format!("{number:04}"))
}

pub(crate) async fn import_cutover(
    owner: &Owner,
    snapshot: PathBuf,
    watermark: i64,
    forgotten: Vec<String>,
) -> Result<Value> {
    let options = Options {
        sha256: digest(&snapshot)?,
        snapshot,
        watermark,
        forgotten,
    };
    import_locked(
        &owner.data.join("handoff.sqlite"),
        options,
        Origin::Cutover,
        None,
    )
    .await
}

/// Import the settled copy an upgrade reads into a new history file.
pub(crate) async fn import_upgrade(
    destination: &Path,
    snapshot: PathBuf,
    watermark: i64,
    mark: &crate::upgrade::Mark<'_>,
) -> Result<Value> {
    let options = Options {
        sha256: digest(&snapshot)?,
        snapshot,
        watermark,
        forgotten: Vec::new(),
    };
    let origin = if mark.carried {
        Origin::Live
    } else {
        Origin::Upgrade
    };
    import_locked(destination, options, origin, Some(mark)).await
}

/// The upgrade that made a history file, what it read, and whether the Host's own store took the people. It
/// outlives every later import.
pub(crate) struct Takeover {
    pub operation: String,
    pub source_sha256: String,
    pub live: bool,
}

/// None in any other file.
pub(crate) async fn takeover(history: &Path) -> Option<Takeover> {
    let options = SqliteConnectOptions::new()
        .filename(history)
        .pragma("trusted_schema", "OFF");
    let mut db = SqliteConnection::connect_with(&options).await.ok()?;
    let found: Option<(String, String, bool)> =
        sqlx::query_as("SELECT operation,source_sha256,live FROM takeover WHERE id=1")
            .fetch_optional(&mut db)
            .await
            .ok()
            .flatten();
    db.close().await.ok()?;
    found.map(|(operation, source_sha256, live)| Takeover {
        operation,
        source_sha256,
        live,
    })
}

/// Everybody who was merged into these people, or whom they were merged into.
const FAMILY: &str = "WITH RECURSIVE family(id) AS (SELECT value FROM json_each(?) UNION
  SELECT iif(p.id=f.id,p.merged_into_person_id,p.id) FROM family f JOIN persons p ON p.id=f.id OR p.merged_into_person_id=f.id)
 SELECT id FROM family WHERE id IS NOT NULL";

async fn import_locked(
    destination: &Path,
    options: Options,
    origin: Origin,
    mark: Option<&crate::upgrade::Mark<'_>>,
) -> Result<Value> {
    // From then on the Host's own store has the people and what they said, and forgets them there only.
    if mark.is_none()
        && takeover(destination)
            .await
            .is_some_and(|takeover| takeover.live)
    {
        return Err(crate::refused(
            "this directory was taken over from a Python Yuki with its people, chats and memories; no older history can be imported beside them",
        ));
    }
    let source = options.snapshot.canonicalize()?;
    let directory = destination.parent().ok_or("history without a directory")?;
    if (origin == Origin::Snapshot && source.starts_with(directory))
        || !source.is_file()
        || options.watermark < 0
        || options.sha256 != digest(&source)?
    {
        return Err("invalid or inconsistent snapshot".into());
    }
    let input = SqliteConnectOptions::new()
        .filename(&source)
        .read_only(true)
        .immutable(true)
        .pragma("trusted_schema", "OFF")
        .pragma("query_only", "ON");
    let mut src = SqliteConnection::connect_with(&input).await?;
    if !ordinary(&mut src, "alembic_version").await? {
        return Err("missing Alembic version".into());
    }
    let versions: Vec<String> =
        sqlx::query_scalar("SELECT version_num FROM alembic_version LIMIT 2")
            .fetch_all(&mut src)
            .await?;
    let [revision] = versions.as_slice() else {
        return Err("expected one source revision".into());
    };
    if !supported(revision) {
        return Err("unsupported Yuki revision".into());
    }
    let number = revision.parse::<u32>()?;
    let mut projections = vec![];
    for table in tables::ALL {
        if ordinary(&mut src, table.name).await? {
            if number < table.since {
                return Err("table newer than the declared revision".into());
            }
            projections.push((
                table,
                select(&mut src, table, origin == Origin::Live).await?,
            ));
        } else if table.required {
            return Err(format!("missing identity or evidence table {}", table.name).into());
        }
    }
    match fs::symlink_metadata(destination) {
        Ok(m) => {
            if !m.is_file() {
                return Err("unexpected destination type".into());
            }
            #[cfg(unix)]
            {
                use std::os::unix::fs::MetadataExt;
                if m.nlink() != 1 || m.mode() & 0o077 != 0 {
                    return Err("history file must be private".into());
                }
            }
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            let mut file = fs::OpenOptions::new();
            file.write(true).create_new(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                file.mode(0o600);
            }
            file.open(destination)?;
        }
        Err(e) => return Err(e.into()),
    }
    let mut out = SqliteConnection::connect_with(
        &SqliteConnectOptions::new()
            .filename(destination)
            .pragma("trusted_schema", "OFF")
            .pragma("secure_delete", "ON"),
    )
    .await?;
    let mut tx = out.begin().await?;
    sqlx::raw_sql("CREATE TABLE IF NOT EXISTS source_import(id INTEGER PRIMARY KEY CHECK(id=1),digest TEXT NOT NULL,watermark INTEGER NOT NULL,revision TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS takeover(id INTEGER PRIMARY KEY CHECK(id=1),operation TEXT NOT NULL,source_sha256 TEXT NOT NULL,live INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS redactions(person TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS history(domain TEXT NOT NULL,namespace TEXT NOT NULL,source_key TEXT NOT NULL,disposition TEXT NOT NULL,payload TEXT,PRIMARY KEY(domain,namespace,source_key));")
        .execute(&mut *tx).await?;
    let previous: Option<(String, i64)> =
        sqlx::query_as("SELECT digest,watermark FROM source_import WHERE id=1")
            .fetch_optional(&mut *tx)
            .await?;
    if previous.as_ref().is_some_and(|(hash, mark)| {
        options.watermark < *mark || options.watermark == *mark && options.sha256 != *hash
    }) {
        return Err("stale or conflicting snapshot barrier".into());
    }
    let mut revoked = false;
    for person in &options.forgotten {
        if person.trim().is_empty() {
            return Err("empty erasure identity".into());
        }
        revoked |= sqlx::query("INSERT OR IGNORE INTO redactions VALUES(?)")
            .bind(person)
            .execute(&mut *tx)
            .await?
            .rows_affected()
            > 0;
    }
    let replay = !revoked && previous == Some((options.sha256.clone(), options.watermark));
    if !replay {
        let mut redacted: BTreeSet<String> = sqlx::query_scalar("SELECT person FROM redactions")
            .fetch_all(&mut *tx)
            .await?
            .into_iter()
            .collect();
        // Whoever was merged into them, or they into, is the same person.
        let merges: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info('persons') WHERE name='merged_into_person_id')",
        )
        .fetch_one(&mut src)
        .await?;
        if merges {
            let family: Vec<String> = sqlx::query_scalar(FAMILY)
                .bind(serde_json::to_string(&redacted)?)
                .fetch_all(&mut src)
                .await?;
            redacted.extend(family);
        }
        sqlx::query("DELETE FROM history").execute(&mut *tx).await?;
        let back = if origin == Origin::Live {
            BTreeSet::new()
        } else {
            let newest: i64 = sqlx::query_scalar("SELECT coalesce(max(id),0) FROM chat_events")
                .fetch_one(&mut src)
                .await?;
            let last = if origin == Origin::Upgrade {
                newest.max(options.watermark)
            } else {
                newest
            };
            crate::upgrade::taken_back(&mut src, last)
                .await?
                .events
                .into_iter()
                .map(|event| event.to_string())
                .collect()
        };
        let mut state = classify::State::new(redacted, back);
        for (table, sql) in projections {
            let mut rows = sqlx::query(&sql).fetch(&mut src);
            while let Some(row) = rows.try_next().await? {
                let raw: Value = serde_json::from_str(row.try_get("projection")?)?;
                // Every row is read either way: whose a work was takes the people and chats to say.
                let item = state.project(table, raw)?;
                if origin == Origin::Live && !tables::WORK.contains(&table.name) {
                    continue;
                }
                sqlx::query("INSERT INTO history VALUES(?,?,?,?,?)")
                    .bind(table.name)
                    .bind(item.namespace)
                    .bind(item.key)
                    .bind(item.status)
                    .bind(item.payload)
                    .execute(&mut *tx)
                    .await?;
            }
        }
        state.finish(&mut tx).await?;
        if let Some(mark) = mark {
            sqlx::query("INSERT INTO takeover VALUES(1,?,?,?)")
                .bind(mark.operation)
                .bind(mark.source_sha256)
                .bind(mark.carried)
                .execute(&mut *tx)
                .await?;
        }
        sqlx::query("INSERT OR REPLACE INTO source_import VALUES(1,?,?,?)")
            .bind(&options.sha256)
            .bind(options.watermark)
            .bind(revision)
            .execute(&mut *tx)
            .await?;
    }
    let mut counts = BTreeMap::<String, BTreeMap<String, i64>>::new();
    for row in sqlx::query(
        "SELECT domain,disposition,count(*) AS n FROM history GROUP BY domain,disposition",
    )
    .fetch_all(&mut *tx)
    .await?
    {
        counts
            .entry(row.try_get("domain")?)
            .or_default()
            .insert(row.try_get("disposition")?, row.try_get("n")?);
    }
    if options.sha256 != digest(&source)? {
        return Err("snapshot changed during import".into());
    }
    tx.commit().await?;
    out.close().await?;
    src.close().await?;
    Ok(
        json!({"revision":revision,"watermark":options.watermark,"source_sha256":options.sha256,
        "replayed":replay,"rows":counts,"authority":"history_only","dispatch_enabled":false}),
    )
}
