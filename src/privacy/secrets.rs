//! Forgotten people's command credentials. `yuki secret` and the sandbox Manager keep every person's in one
//! file beside the model profiles, under one lock. The Host shares that folder and knows who was forgotten,
//! so it takes their entries out, and tries again until it has. An upgrade or a moved model file leaves the
//! earlier file behind; every place is remembered and cleared. `yuki secret set` stores through the Host.
use crate::{
    Result,
    media::blob::Root,
    store::{Mutation, Store},
    tools::contract::Refusal,
};
use serde_json::{Map, Value, json};
use sqlx::SqliteConnection;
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
/// The largest file the `yuki` command and the Manager still read.
const LIMIT: usize = 256 * 1024;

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

/// A place as the database keeps it: from the data directory when it is in the same deployment, which may
/// be moved whole.
fn kept(data: &Path, file: &Path) -> Result<String> {
    let place = data
        .parent()
        .and_then(|deployment| file.strip_prefix(deployment).ok())
        .map_or_else(|| file.to_owned(), |below| Path::new("..").join(below));
    Ok(place.to_str().ok_or(UNAVAILABLE)?.to_owned())
}

/// Remember a place. One that is new may hold people forgotten long ago, so their forgets are open again.
async fn remember(store: &Store, file: &Path) -> Result<()> {
    let data = store.data.as_deref().ok_or(UNAVAILABLE)?;
    let place = kept(data, file)?;
    let known: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM command_secret_places WHERE path=?)")
            .bind(&place)
            .fetch_one(store.readers())
            .await?;
    if !known {
        store.write(Mutation::SecretPlace(place)).await?;
    }
    Ok(())
}

/// Whether a file of command credentials is or was being written there.
fn used(file: &Path) -> Result<bool> {
    Ok(file.try_exists()? || file.with_file_name(LOCK).try_exists()?)
}

/// Remember the files that are there at a start: the present one, the one before an upgrade gave the Host its
/// own model file, and those beside the files that upgrade or yuki.toml names.
pub(crate) async fn find(store: &Store, configured: Option<&Path>) -> Result<()> {
    let data = store.data.clone().ok_or(UNAVAILABLE)?;
    let current = store.command_secrets.clone().ok_or(UNAVAILABLE)?;
    let settings = data.parent().unwrap_or(&data).join("webui-config");
    let mut files = vec![
        current.to_path_buf(),
        settings.join(FILE),
        settings.join("yuki-core").join(FILE),
    ];
    if let Some(profiles) = configured {
        files.push(std::path::absolute(
            data.join(profiles).with_file_name(FILE),
        )?);
    }
    for file in files {
        // One that cannot be looked at may hold something.
        if used(&file).unwrap_or(true) {
            remember(store, &file).await?;
        }
    }
    Ok(())
}

/// The saves that were deleted and may still be in a file. They are nobody's to use.
pub(crate) async fn removed(store: &Store) -> Result<HashSet<String>> {
    Ok(sqlx::query_scalar("SELECT id FROM secret_removals")
        .fetch_all(store.readers())
        .await?
        .into_iter()
        .collect())
}
fn lives(saved: &Value, removed: &HashSet<String>) -> bool {
    saved["id"].as_str().is_none_or(|id| !removed.contains(id))
}

/// The ids of what `owners` saved under one name, in every place that is there. What was saved before ids
/// were kept gets one now.
pub(crate) async fn saves(store: &Store, owners: &[String], name: &str) -> Result<Vec<String>> {
    let fresh = crate::identity::new_id(&mut *store.readers().acquire().await?).await?;
    let places = places(store).await?;
    let (owners, name) = (owners.to_vec(), name.to_owned());
    tokio::task::spawn_blocking(move || {
        let mut ids = Vec::new();
        for (path, _) in places {
            rewrite(&path, |entries| {
                let mut changed = false;
                for owner in &owners {
                    if let Some(saved) = entries
                        .get_mut(owner)
                        .and_then(|saved| saved.get_mut(&name))
                        .and_then(Value::as_object_mut)
                    {
                        if !saved.get("id").is_some_and(Value::is_string) {
                            saved.insert("id".into(), json!(fresh));
                            changed = true;
                        }
                        ids.extend(saved["id"].as_str().map(str::to_owned));
                    }
                }
                changed
            })?;
        }
        Ok(ids)
    })
    .await?
}

/// Delete saves, in the transaction of the command that asked. Says whether one was there until now.
pub(crate) async fn delete(conn: &mut SqliteConnection, ids: &[String]) -> Result<bool> {
    Ok(
        sqlx::query("INSERT OR IGNORE INTO secret_removals SELECT value FROM json_each(?)")
            .bind(serde_json::to_string(ids)?)
            .execute(conn)
            .await?
            .rows_affected()
            > 0,
    )
}

/// Every place, and whether it is the present one.
async fn places(store: &Store) -> Result<Vec<(PathBuf, bool)>> {
    let current = store.command_secrets.clone().ok_or(UNAVAILABLE)?;
    let data = store.data.as_deref().ok_or(UNAVAILABLE)?;
    let present = kept(data, &current)?;
    let earlier: Vec<String> =
        sqlx::query_scalar("SELECT path FROM command_secret_places WHERE path!=? ORDER BY path")
            .bind(present)
            .fetch_all(store.readers())
            .await?;
    let mut places = vec![(current.to_path_buf(), true)];
    for place in earlier {
        let below = place.strip_prefix("../");
        let deployment = data.parent().unwrap_or(data);
        places.push((
            below.map_or_else(|| PathBuf::from(&place), |below| deployment.join(below)),
            false,
        ));
    }
    Ok(places)
}

/// Take deleted saves and every forgotten person's entries out of the files, also those stored while the
/// person was being forgotten, then settle the rows read before the files were. One place that cannot be
/// cleared keeps them all.
pub(crate) async fn clear(store: &Store) -> Result<()> {
    match remaining(store).await?[..] {
        [] => Ok(()),
        _ => Err(UNAVAILABLE.into()),
    }
}

/// Clear every place, and name those that could not be.
async fn remaining(store: &Store) -> Result<Vec<PathBuf>> {
    let places = places(store).await?;
    let settled = pending(store).await?;
    let deleted = removed(store).await?;
    let done: Vec<String> = deleted.iter().cloned().collect();
    let forgotten: HashSet<String> = sqlx::query_scalar("SELECT person FROM forgotten_people")
        .fetch_all(store.readers())
        .await?
        .into_iter()
        .collect();
    let left: Vec<PathBuf> = tokio::task::spawn_blocking(move || {
        places
            .into_iter()
            .filter(|(path, current)| {
                // An earlier folder that is gone may only be unmounted, so what it held is not known.
                let missing = !current && !path.parent().is_some_and(Path::is_dir);
                missing || erase(path, &forgotten, &deleted).is_err()
            })
            .map(|(path, _)| path)
            .collect()
    })
    .await?;
    if left.is_empty() && !(settled.is_empty() && done.is_empty()) {
        store.write(Mutation::SecretsErased(settled, done)).await?;
    }
    Ok(left)
}

/// An earlier place an operator says is gone for good. One that is there is cleared, never dropped.
pub(super) async fn gone(store: &Store, path: &str) -> Result<Value> {
    let file = std::path::absolute(path)?;
    let (_, current) = places(store)
        .await?
        .into_iter()
        .find(|(place, _)| *place == file)
        .ok_or("not_found")?;
    if current || used(&file)? {
        return Err("secret_place_in_use".into());
    }
    let place = kept(store.data.as_deref().ok_or(UNAVAILABLE)?, &file)?;
    store.write(Mutation::SecretPlaceGone(place)).await?;
    Ok(json!({"removed":true}))
}

pub(crate) fn valid_name(name: &str) -> bool {
    (1..=128).contains(&name.len())
        && name.starts_with(|c: char| c.is_ascii_uppercase())
        && name
            .bytes()
            .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == b'_')
        && !["YUKI_JOB_ID", "YUKI_WORK_ID", "YUKI_STEP_LABEL"].contains(&name)
}

/// Store one value for a person who may use it. The writers' lock is held from before the person is looked up
/// until the file is written: a forget that is already done is seen, and a later one clears the file after
/// this. The refusals are upstream's codes and repeat nothing.
pub(crate) async fn save(store: &Store, person: &str, name: &str, value: &str) -> Result<Value> {
    if !valid_name(name) {
        return Err("invalid_name".into());
    }
    if value.trim().chars().count() < 4 {
        return Err("short_secret".into());
    }
    if value.contains(['\0', '\r', '\n']) {
        return Err("invalid_value".into());
    }
    let path = store.command_secrets.clone().ok_or(UNAVAILABLE)?;
    let lock = path.with_file_name(LOCK);
    let held = tokio::task::spawn_blocking(move || hold(&lock))
        .await?
        .map_err(|_| "secret_unavailable")?;
    // Before the first byte: a stop after the write must not leave a place nobody clears.
    remember(store, &path).await?;
    let owners: Option<String> = sqlx::query_scalar(
        "SELECT (SELECT json_group_array(id) FROM (SELECT id FROM persons WHERE id=r.id OR current_root=r.id ORDER BY id!=r.id,id))
         FROM persons p JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         WHERE p.id=? AND p.enabled AND r.enabled
         AND NOT EXISTS(SELECT 1 FROM forgotten_people f WHERE f.person IN(p.id,r.id))",
    )
    .bind(person)
    .fetch_optional(store.readers())
    .await?;
    let owners: Vec<String> = serde_json::from_str(&owners.ok_or("secret_owner_required")?)?;
    let id = crate::identity::new_id(&mut *store.readers().acquire().await?).await?;
    let (name, saved) = (name.to_owned(), json!({"id":id,"value":value}));
    tokio::task::spawn_blocking(move || {
        let written = put(&path, &owners, &name, saved);
        drop(held);
        written
    })
    .await?
    .map_err(|error| match error.to_string().as_str() {
        "secret_file_full" => "secret_file_full",
        _ => "secret_unavailable",
    })?;
    Ok(json!({"stored":true}))
}

/// With the lock held: the value under the first owner, and under no other. The file is replaced whole.
fn put(path: &Path, owners: &[String], name: &str, saved: Value) -> Result<()> {
    let folder = path.parent().ok_or(UNAVAILABLE)?;
    let root = Root::open(&folder.canonicalize()?)?;
    let mut entries: Map<String, Value> = match root.private_snapshot_optional(FILE)? {
        Some(current) if !current.data.is_empty() => {
            serde_json::from_slice(&current.data).map_err(|_| UNAVAILABLE)?
        }
        _ => Map::new(),
    };
    for owner in owners {
        if let Some(earlier) = entries.get_mut(owner).and_then(Value::as_object_mut) {
            earlier.remove(name);
        }
    }
    entries
        .entry(owners.first().ok_or(UNAVAILABLE)?.clone())
        .or_insert_with(|| json!({}))
        .as_object_mut()
        .ok_or(UNAVAILABLE)?
        .insert(name.to_owned(), saved);
    let data = serde_json::to_vec(&entries)?;
    if data.len() > LIMIT {
        return Err("secret_file_full".into());
    }
    root.unlink(STAGED)?;
    root.stage(STAGED, &data)?;
    root.replace(STAGED, FILE)
}

/// Where the file is, whether every place is clear of forgotten people now, and which are not.
pub(super) async fn check(store: &Store) -> Result<Value> {
    let path = store.command_secrets.clone().ok_or(UNAVAILABLE)?;
    // A `yuki` of an earlier version writes the file itself and asks for this afterwards.
    if used(&path)? {
        remember(store, &path).await?;
    }
    let left = remaining(store).await;
    let names: Vec<_> = left
        .iter()
        .flatten()
        .map(|path| path.to_string_lossy())
        .collect();
    let cleared = left.as_ref().is_ok_and(Vec::is_empty);
    Ok(
        json!({"file":path.to_str().ok_or(UNAVAILABLE)?,"cleared":cleared,"pending":pending(store).await?.len(),
        "not_cleared":names}),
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
                    eprintln!(
                        "deleted or forgotten people's command secrets are not cleared yet; retrying"
                    );
                }
                reported = due;
            }
            tokio::time::sleep(RETRY).await;
            due = due
                || pending(&store).await.is_ok_and(|rows| !rows.is_empty())
                || removed(&store).await.is_ok_and(|rows| !rows.is_empty());
        }
    })
}

/// What `owners`, one person and the people merged into them, saved: each name and when a command last used
/// it. The values stay in the file.
pub(crate) fn names(
    path: &Path,
    owners: &[String],
    removed: &HashSet<String>,
) -> Result<BTreeMap<String, Option<String>>> {
    let entries = read(path)?;
    let mut found = BTreeMap::new();
    // The person's own entry is read last, so it wins over one a merge brought.
    for owner in owners.iter().rev() {
        let saved = entries.get(owner).and_then(Value::as_object);
        let lives = |(_, saved): &(&String, &Value)| lives(saved, removed);
        for (name, saved) in saved.into_iter().flatten().filter(lives) {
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

fn erase(path: &Path, forgotten: &HashSet<String>, removed: &HashSet<String>) -> Result<()> {
    rewrite(path, |entries| {
        let mut changed = false;
        entries.retain(|owner, saved| {
            let held = saved.as_object().map_or(0, Map::len);
            if let Some(saved) = saved.as_object_mut() {
                saved.retain(|_, one| lives(one, removed));
            }
            let left = saved.as_object().map_or(0, Map::len);
            let stays = !forgotten.contains(owner) && (left > 0 || held == 0);
            changed |= !stays || left < held;
            stays
        });
        changed
    })
}

/// Change a file under the writers' lock, if it is there and `change` says that it did.
fn rewrite(path: &Path, change: impl FnOnce(&mut Map<String, Value>) -> bool) -> Result<()> {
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
    if !change(&mut entries) {
        return Ok(());
    }
    root.unlink(STAGED)?;
    root.stage(STAGED, &serde_json::to_vec(&entries)?)?;
    root.replace(STAGED, FILE)
}

/// The values `owners`, one person and the people merged into them, saved under `names`, each marked as
/// used now. No refusal quotes a value.
pub(crate) fn resolve(
    path: &Path,
    owners: &[String],
    names: &[String],
    now: &str,
    removed: &HashSet<String>,
) -> std::result::Result<Map<String, Value>, Refusal> {
    select(path, owners, names, now, removed).map_err(|error| match error.downcast::<Refusal>() {
        Ok(refusal) => *refusal,
        Err(_) => Refusal::new("secret_unavailable", "无法访问私有密钥文件。"),
    })
}
fn select(
    path: &Path,
    owners: &[String],
    names: &[String],
    now: &str,
    removed: &HashSet<String>,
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
                    .and_then(|saved| saved.get(name))
                    .is_some_and(|saved| lives(saved, removed))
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
    if data.len() > LIMIT {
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
    fn a_place_in_the_deployment_moves_with_it() {
        let data = Path::new("/srv/yuki/data");
        for (file, expected) in [
            ("/srv/yuki/webui-config/x", "../webui-config/x"),
            ("/srv/yuki/data/x", "../data/x"),
            ("/etc/yuki/x", "/etc/yuki/x"),
        ] {
            assert_eq!(kept(data, Path::new(file)).unwrap(), expected);
        }
    }

    #[test]
    fn a_stored_value_replaces_the_whole_family_s_and_no_one_else_s() {
        let folder = std::env::temp_dir().join(format!("yuki-secret-put-{}", std::process::id()));
        std::fs::create_dir(&folder).unwrap();
        let path = folder.join(FILE);
        let owners = ["root".to_owned(), "merged".to_owned()];
        put(&path, &owners[1..], "KEY", "earlier").unwrap();
        put(&path, &["other".to_owned()], "KEY", "theirs").unwrap();
        // What a stopped write left does not stop the next one.
        std::fs::write(folder.join(STAGED), "half").unwrap();
        put(&path, &owners, "KEY", "value").unwrap();
        let read = || std::fs::read(&path).unwrap();
        let saved: Value = serde_json::from_slice(&read()).unwrap();
        assert_eq!(
            saved,
            json!({"root":{"KEY":{"value":"value"}},"merged":{},"other":{"KEY":{"value":"theirs"}}})
        );
        let before = read();
        let full = put(&path, &owners, "KEY", &"x".repeat(LIMIT)).unwrap_err();
        assert_eq!(full.to_string(), "secret_file_full");
        assert_eq!(read(), before);
        for (name, valid) in [
            ("A_1", true),
            ("a", false),
            ("1A", false),
            ("", false),
            ("YUKI_JOB_ID", false),
        ] {
            assert_eq!(valid_name(name), valid, "{name}");
        }
        std::fs::remove_dir_all(&folder).unwrap();
    }

    #[test]
    fn a_family_sees_its_names_and_loses_the_one_it_deletes() {
        let folder =
            std::env::temp_dir().join(format!("yuki-command-names-{}", std::process::id()));
        std::fs::create_dir(&folder).unwrap();
        let path = folder.join(FILE);
        let family = ["root".to_owned(), "merged".to_owned()];
        assert!(names(&path, &family).unwrap().is_empty());
        let root = Root::open(&folder.canonicalize().unwrap()).unwrap();
        let saved = json!({"root":{"BOTH":{"value":"mine","last_use":"now"}},
            "merged":{"BOTH":{"value":"theirs"},"TWO":{"value":"second"}},"other":{"BOTH":{"value":"third"}}});
        root.stage(STAGED, saved.to_string().as_bytes()).unwrap();
        root.replace(STAGED, FILE).unwrap();
        let both = ("BOTH".to_owned(), Some("now".to_owned()));
        assert_eq!(
            names(&path, &family).unwrap(),
            BTreeMap::from([both, ("TWO".to_owned(), None)])
        );
        assert!(contains_value(&path, "a text with third in it").unwrap());
        assert!(!contains_value(&path, "a text with a fourth").unwrap());
        assert!(remove(&path, &family, "BOTH").unwrap());
        assert!(!remove(&path, &family, "BOTH").unwrap());
        assert_eq!(
            names(&path, &family).unwrap(),
            BTreeMap::from([("TWO".to_owned(), None)])
        );
        assert_eq!(names(&path, &["other".to_owned()]).unwrap().len(), 1);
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
