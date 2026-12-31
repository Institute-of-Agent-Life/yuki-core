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
    collections::{BTreeMap, HashSet},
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

/// What `owners`, one person and the people merged into them, saved: each name and when a command last used
/// it. The values stay in the file.
pub(crate) fn names(path: &Path, owners: &[String]) -> Result<BTreeMap<String, Option<String>>> {
    let entries = read(path)?;
    let mut found = BTreeMap::new();
    // The person's own entry is read last, so it wins over one a merge brought.
    for owner in owners.iter().rev() {
        for (name, saved) in entries.get(owner).and_then(Value::as_object).into_iter().flatten() {
            found.insert(name.clone(), saved["last_use"].as_str().map(str::to_owned));
        }
    }
    Ok(found)
}

/// Whether a text holds anybody's saved value. The answer names neither the value nor its owner.
pub(crate) fn contains_value(path: &Path, text: &str) -> Result<bool> {
    Ok(read(path)?
        .values()
        .filter_map(Value::as_object)
        .flat_map(Map::values)
        .filter_map(|saved| saved["value"].as_str())
        .any(|value| !value.is_empty() && text.contains(value)))
}

fn read(path: &Path) -> Result<Map<String, Value>> {
    let folder = path.parent().ok_or(UNAVAILABLE)?;
    if !folder.try_exists()? {
        return Ok(Map::new());
    }
    match Root::open(&folder.canonicalize()?)?.private_snapshot_optional(FILE)? {
        Some(current) if !current.data.is_empty() => {
            serde_json::from_slice(&current.data).map_err(|_| UNAVAILABLE.into())
        }
        _ => Ok(Map::new()),
    }
}

/// The one way this process rewrites the file: read, change and replace it whole under the writers' lock.
/// A change that fails leaves it as it was.
fn rewrite<T>(path: &Path, change: impl FnOnce(&mut Map<String, Value>) -> Result<T>) -> Result<T> {
    let folder = path.parent().ok_or(UNAVAILABLE)?.canonicalize()?;
    let root = Root::open(&folder)?;
    let _held = hold(&folder.join(LOCK))?;
    let current = root.private_snapshot_optional(FILE)?;
    let mut entries: Map<String, Value> = match &current {
        Some(current) if !current.data.is_empty() => {
            serde_json::from_slice(&current.data).map_err(|_| UNAVAILABLE)?
        }
        _ => Map::new(),
    };
    let before = entries.clone();
    let result = change(&mut entries)?;
    if entries != before {
        let data = serde_json::to_vec(&entries)?;
        if data.len() > MAX_BYTES {
            return Err(Refusal::new("secret_file_full", "密钥文件容量不足。").into());
        }
        root.unlink(STAGED)?;
        root.stage(STAGED, &data)?;
        root.replace(STAGED, FILE)?;
    }
    Ok(result)
}

/// A refusal keeps its words; anything else could quote the file, so it is only named.
fn spoken<T>(result: Result<T>) -> std::result::Result<T, Refusal> {
    result.map_err(|error| match error.downcast::<Refusal>() {
        Ok(refusal) => *refusal,
        Err(_) => Refusal::new("secret_unavailable", "无法访问私有密钥文件。"),
    })
}

/// Whether a command secret may have this name.
pub(crate) fn nameable(name: &str) -> bool {
    (1..=128).contains(&name.len())
        && name.starts_with(|c: char| c.is_ascii_uppercase())
        && name
            .bytes()
            .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == b'_')
        && !matches!(name, "YUKI_JOB_ID" | "YUKI_WORK_ID" | "YUKI_STEP_LABEL")
}

/// Save a value under `owners`' name, or with none take the name out. Says whether there was one.
///
/// A forget cannot be overtaken by this write. The forget commits its row in `forgotten_people` before it
/// clears the file, and the row is looked for here after the file was written: either the forget's own
/// clearing comes after this write and takes it out, or its row is already there and this call clears it.
/// A stop in between leaves the check every start makes.
pub(crate) async fn put(
    store: &Store,
    owners: &[String],
    name: &str,
    value: Option<&str>,
) -> Result<bool> {
    if let Some(value) = value {
        if !nameable(name) {
            return Err(Refusal::new(
                "invalid_name",
                "名称用大写英文字母开头，后接大写字母、数字或下划线。",
            )
            .into());
        }
        if value.trim().chars().count() < 4 {
            return Err(Refusal::new(
                "short_secret",
                "密钥太短，遮盖时会误删正常输出，至少需要四个字符。",
            )
            .into());
        }
        if value.contains(['\0', '\r', '\n']) {
            return Err(Refusal::new("invalid_value", "密钥必须是单行文本。").into());
        }
    }
    let path = store.command_secrets.clone().ok_or(UNAVAILABLE)?;
    let (family, named, saved) = (
        owners.to_vec(),
        name.to_owned(),
        value.map(|value| json!({"value":value})),
    );
    let removed = tokio::task::spawn_blocking(move || {
        spoken(rewrite(&path, |entries| {
            let mut removed = false;
            for owner in &family {
                if let Some(saved) = entries.get_mut(owner).and_then(Value::as_object_mut) {
                    removed |= saved.remove(&named).is_some();
                }
            }
            if let Some(saved) = saved {
                let owner = family.first().ok_or(UNAVAILABLE)?;
                entries
                    .entry(owner.clone())
                    .or_insert_with(|| json!({}))
                    .as_object_mut()
                    .ok_or(UNAVAILABLE)?
                    .insert(named, saved);
            }
            entries.retain(|_, saved| saved.as_object().is_none_or(|saved| !saved.is_empty()));
            Ok(removed)
        }))
    })
    .await??;
    let forgotten: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM forgotten_people WHERE person IN(SELECT value FROM json_each(?)))",
    )
    .bind(serde_json::to_string(owners)?)
    .fetch_one(store.readers())
    .await?;
    if forgotten {
        clear(store).await?;
        return Err(Refusal::new("secret_owner_required", "需要当前可用的本人身份。").into());
    }
    Ok(removed)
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
    spoken(select(path, owners, names, now))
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
    rewrite(path, |entries| {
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
        Ok(selected)
    })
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
    fn a_family_sees_its_names_and_a_text_with_a_saved_value_is_known() {
        let folder =
            std::env::temp_dir().join(format!("yuki-command-names-{}", std::process::id()));
        std::fs::create_dir(&folder).unwrap();
        let path = folder.join(FILE);
        assert!(names(&path, &["root".into()]).unwrap().is_empty());
        rewrite(&path, |entries| {
            entries.insert(
                "root".into(),
                json!({"BOTH":{"value":"mine","last_use":"now"}}),
            );
            entries.insert(
                "merged".into(),
                json!({"BOTH":{"value":"theirs"},"TWO":{"value":"second"}}),
            );
            entries.insert("other".into(), json!({"THREE":{"value":"third"}}));
            Ok(())
        })
        .unwrap();
        let found = names(&path, &["root".into(), "merged".into()]).unwrap();
        assert_eq!(
            found,
            [("BOTH".to_owned(), Some("now".to_owned())), ("TWO".to_owned(), None)].into()
        );
        assert!(contains_value(&path, "a text with third in it").unwrap());
        assert!(!contains_value(&path, "a text with a fourth").unwrap());
        // A refused change leaves the file as it was.
        let refused = rewrite(&path, |entries| {
            entries.clear();
            Err::<(), _>(UNAVAILABLE.into())
        });
        assert!(refused.is_err());
        assert_eq!(read(&path).unwrap().len(), 3);
        for (name, good) in [("A_1", true), ("a", false), ("1A", false), ("YUKI_WORK_ID", false), ("", false)] {
            assert_eq!(nameable(name), good, "{name}");
        }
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
