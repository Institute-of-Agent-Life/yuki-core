//! Forgotten people's command credentials. `yuki secret` and the sandbox Manager keep every person's in one
//! file beside the model profiles, under one lock. The Host shares that folder and knows who was forgotten,
//! so it takes their entries out, and tries again until it has.
use crate::{
    Result,
    media::blob::Root,
    store::{Mutation, Store},
    tools::contract::Refusal,
};
use serde_json::{Map, Value, json};
use std::{
    collections::HashSet,
    fs::{File, OpenOptions, TryLockError},
    path::{Path, PathBuf},
    time::Duration,
};

/// No forget is complete while this is what clearing the file came to.
pub(crate) const UNAVAILABLE: &str = "command_secrets_unavailable";
const FILE: &str = "command.secrets.json";
const LOCK: &str = ".command.secrets.lock";
const STAGED: &str = ".command.secrets.staged";
const RETRY: Duration = Duration::from_secs(5);

/// The file, found as the `yuki` command finds it: beside the profiles the environment names, or else the
/// configuration, or else the image.
pub(crate) fn location(data: &Path, configured: Option<&Path>) -> Result<PathBuf> {
    let profiles = std::env::var_os("MODEL_PROFILES_FILE")
        .filter(|name| !name.is_empty())
        .map(PathBuf::from)
        .or_else(|| configured.map(|name| data.join(name)))
        .unwrap_or_else(|| "webui-config/model_profiles.toml".into());
    Ok(std::path::absolute(profiles.with_file_name(FILE))?)
}

pub(crate) async fn pending(store: &Store) -> Result<Vec<String>> {
    Ok(
        sqlx::query_scalar("SELECT person FROM pending_secret_erasures ORDER BY person")
            .fetch_all(store.readers())
            .await?,
    )
}

/// Take every forgotten person's entries out of the file, also those stored while the person was being
/// forgotten, then settle the rows read before the file was.
pub(crate) async fn clear(store: &Store) -> Result<()> {
    let path = store.command_secrets.clone().ok_or(UNAVAILABLE)?;
    let settled = pending(store).await?;
    let forgotten: HashSet<String> = sqlx::query_scalar("SELECT person FROM forgotten_people")
        .fetch_all(store.readers())
        .await?
        .into_iter()
        .collect();
    tokio::task::spawn_blocking(move || erase(&path, &forgotten)).await??;
    if !settled.is_empty() {
        store.write(Mutation::SecretsErased(settled)).await?;
    }
    Ok(())
}

/// Where the file is, and whether it is clear of forgotten people now.
pub(super) async fn check(store: &Store) -> Result<Value> {
    let path = store.command_secrets.clone().ok_or(UNAVAILABLE)?;
    let cleared = clear(store).await.is_ok();
    Ok(
        json!({"file":path.to_str().ok_or(UNAVAILABLE)?,"cleared":cleared,"pending":pending(store).await?.len()}),
    )
}

pub(crate) fn start(store: Store) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        // A command killed between storing a secret and asking for this check leaves no row, so the start looks
        // whatever the table says.
        let (mut due, mut reported) = (true, false);
        loop {
            if due {
                due = clear(&store).await.is_err();
                if due && !reported {
                    // The error is not repeated: it could quote the file.
                    eprintln!("forgotten people's command secrets are not cleared yet; retrying");
                }
                reported = due;
            }
            tokio::time::sleep(RETRY).await;
            due = due || pending(&store).await.is_ok_and(|rows| !rows.is_empty());
        }
    })
}

/// The names of one person's command secrets. The values stay in the file.
pub(crate) fn names(path: &Path, person: &str) -> Result<Vec<String>> {
    let folder = path.parent().ok_or(UNAVAILABLE)?;
    if !folder.try_exists()? {
        return Ok(Vec::new());
    }
    let Some(current) = Root::open(&folder.canonicalize()?)?.snapshot_optional(FILE)? else {
        return Ok(Vec::new());
    };
    if current.data.is_empty() {
        return Ok(Vec::new());
    }
    let entries: Map<String, Value> =
        serde_json::from_slice(&current.data).map_err(|_| UNAVAILABLE)?;
    Ok(entries
        .get(person)
        .and_then(Value::as_object)
        .map(|named| named.keys().cloned().collect())
        .unwrap_or_default())
}

fn erase(path: &Path, forgotten: &HashSet<String>) -> Result<()> {
    let folder = path.parent().ok_or(UNAVAILABLE)?;
    if !folder.try_exists()? {
        return Ok(());
    }
    let root = Root::open(&folder.canonicalize()?)?;
    let lock = folder.join(LOCK);
    // A writer takes the lock before it creates the file.
    if !lock.try_exists()? && root.snapshot_optional(FILE)?.is_none() {
        return Ok(());
    }
    let _held = hold(&lock)?;
    let Some(current) = root.snapshot_optional(FILE)? else {
        return Ok(());
    };
    if current.data.is_empty() {
        return Ok(());
    }
    let mut entries: Map<String, Value> =
        serde_json::from_slice(&current.data).map_err(|_| UNAVAILABLE)?;
    let before = entries.len();
    entries.retain(|owner, _| !forgotten.contains(owner));
    if entries.len() == before {
        return Ok(());
    }
    root.unlink(STAGED)?;
    root.stage(STAGED, &serde_json::to_vec(&entries)?)?;
    root.replace(STAGED, FILE)
}

/// The largest file the `yuki` command and the Manager still read.
const MAX_BYTES: usize = 256 * 1024;

/// The values `owners`, one person and the people merged into them, saved under `names`, each marked as
/// used now. No refusal quotes a value.
pub(crate) fn resolve(
    path: &Path,
    owners: &[String],
    names: &[String],
    now: &str,
) -> std::result::Result<Map<String, Value>, Refusal> {
    select(path, owners, names, now).map_err(|error| match error.downcast::<Refusal>() {
        Ok(refusal) => *refusal,
        Err(_) => Refusal::new("secret_unavailable", "无法访问私有密钥文件。"),
    })
}
fn select(
    path: &Path,
    owners: &[String],
    names: &[String],
    now: &str,
) -> Result<Map<String, Value>> {
    let missing = |name: &str| {
        Refusal::new(
            "secret_missing",
            format!("找不到本人密钥 {name}，命令没有执行。"),
        )
    };
    let folder = path.parent().ok_or(UNAVAILABLE)?;
    if !folder.try_exists()? {
        return Err(missing(names.first().ok_or(UNAVAILABLE)?).into());
    }
    let root = Root::open(&folder.canonicalize()?)?;
    let _held = hold(&folder.join(LOCK))?;
    let mut entries: Map<String, Value> = match root.private_snapshot_optional(FILE)? {
        Some(current) if !current.data.is_empty() => {
            serde_json::from_slice(&current.data).map_err(|_| UNAVAILABLE)?
        }
        _ => Map::new(),
    };
    let mut selected = Map::new();
    for name in names {
        let holders: Vec<&String> = owners
            .iter()
            .filter(|owner| {
                entries
                    .get(*owner)
                    .is_some_and(|saved| saved.get(name).is_some())
            })
            .collect();
        let owner = match holders[..] {
            [] => return Err(missing(name).into()),
            [owner] => owner,
            _ => {
                return Err(Refusal::new(
                    "secret_ambiguous",
                    format!("合并后有同名密钥 {name}，请重新设置。"),
                )
                .into());
            }
        };
        let saved = &mut entries[owner.as_str()][name.as_str()];
        let value = saved["value"].as_str().ok_or(UNAVAILABLE)?.to_owned();
        saved["last_use"] = json!(now);
        selected.insert(name.clone(), json!(value));
    }
    let data = serde_json::to_vec(&entries)?;
    if data.len() > MAX_BYTES {
        return Err(Refusal::new("secret_file_full", "密钥文件容量不足。").into());
    }
    root.unlink(STAGED)?;
    root.stage(STAGED, &data)?;
    root.replace(STAGED, FILE)?;
    Ok(selected)
}

/// The writers' lock. They hold it for one read and one write of a small file.
fn hold(path: &Path) -> Result<File> {
    let mut options = OpenOptions::new();
    options.read(true).write(true).create(true).truncate(false);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o660);
    }
    let file = options.open(path)?;
    for _ in 0..50 {
        match file.try_lock() {
            Ok(()) => return Ok(file),
            Err(TryLockError::WouldBlock) => std::thread::sleep(Duration::from_millis(100)),
            Err(TryLockError::Error(error)) => return Err(error.into()),
        }
    }
    Err(UNAVAILABLE.into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_name_resolves_to_the_one_value_its_family_saved() {
        let folder =
            std::env::temp_dir().join(format!("yuki-command-values-{}", std::process::id()));
        std::fs::create_dir(&folder).unwrap();
        let path = folder.join(FILE);
        let saved = json!({"root":{"ONE":{"value":"first"},"BOTH":{"value":"mine"}},
            "merged":{"TWO":{"value":"second"},"BOTH":{"value":"theirs"}},"other":{"THREE":{"value":"third"}}});
        let root = Root::open(&folder.canonicalize().unwrap()).unwrap();
        root.stage(STAGED, saved.to_string().as_bytes()).unwrap();
        root.replace(STAGED, FILE).unwrap();
        let owners = ["root".to_owned(), "merged".to_owned()];
        let read = |names: &[&str]| {
            let names: Vec<String> = names.iter().map(|n| (*n).to_owned()).collect();
            resolve(&path, &owners, &names, "2026-01-01T00:00:00+00:00")
        };
        let values = read(&["ONE", "TWO"]).unwrap();
        assert_eq!(Value::Object(values), json!({"ONE":"first","TWO":"second"}));
        assert_eq!(read(&["ONE", "THREE"]).unwrap_err().error, "secret_missing");
        assert_eq!(read(&["BOTH"]).unwrap_err().error, "secret_ambiguous");
        let mut used = saved.clone();
        used["root"]["ONE"]["last_use"] = json!("2026-01-01T00:00:00+00:00");
        used["merged"]["TWO"]["last_use"] = json!("2026-01-01T00:00:00+00:00");
        let left: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        assert_eq!(left, used);
        std::fs::write(&path, r#"{"root":{"ONE":"private"#).unwrap();
        assert_eq!(read(&["ONE"]).unwrap_err().error, "secret_unavailable");
        std::fs::remove_dir_all(&folder).unwrap();
    }

    #[test]
    fn only_forgotten_owners_leave_the_file() {
        let folder =
            std::env::temp_dir().join(format!("yuki-command-secrets-{}", std::process::id()));
        std::fs::create_dir(&folder).unwrap();
        let path = folder.join(FILE);
        let forgotten = HashSet::from(["gone".to_owned()]);
        erase(&path, &forgotten).unwrap();
        assert!(!folder.join(LOCK).exists());
        let kept = json!({"stays":{"KEY":{"value":"kept"}}});
        let mut both = kept.clone();
        both["gone"] = json!({"KEY":{"value":"private"}});
        std::fs::write(&path, both.to_string()).unwrap();
        erase(&path, &forgotten).unwrap();
        let read = || std::fs::read(&path).unwrap();
        assert_eq!(serde_json::from_slice::<Value>(&read()).unwrap(), kept);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = std::fs::metadata(&path).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o600);
        }
        std::fs::write(&path, r#"{"gone":{"KEY":"private"#).unwrap();
        let refused = erase(&path, &forgotten).unwrap_err();
        assert_eq!(refused.to_string(), UNAVAILABLE);
        std::fs::remove_dir_all(&folder).unwrap();
    }
}
