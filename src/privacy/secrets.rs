//! Forgotten people's command credentials. `yuki secret` and the sandbox Manager keep every person's in one
//! file beside the model profiles, under one lock. The Host shares that folder and knows who was forgotten,
//! so it takes their entries out, and tries again until it has. An upgrade or a moved model file leaves the
//! earlier file behind, so the database lists every place the settings ever named. A forget and a deleted name go
//! over the whole list, each place under its lock. `yuki secret set` stores through the Host.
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
    io::ErrorKind,
    path::{Path, PathBuf},
    time::Duration,
};

/// No forget is complete while this is what clearing the file came to.
pub(crate) const UNAVAILABLE: &str = "command_secrets_unavailable";
const FILE: &str = "command.secrets.json";
const LOCK: &str = ".command.secrets.lock";
const STAGED: &str = ".command.secrets.staged";
/// What an earlier `yuki` named the file it was writing.
const UNFINISHED: &str = ".yuki-config-";
/// Such a write takes no time. One this old was given up.
const ABANDONED: Duration = Duration::from_secs(60);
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

/// One place of the list.
struct Place {
    /// As the database keeps it.
    kept: String,
    file: PathBuf,
    /// Whether credentials are known to have been there.
    used: bool,
}

/// List a place. One that is found to be used may hold people forgotten long ago, so their forgets are open again.
async fn note(store: &Store, file: &Path, used: bool) -> Result<String> {
    let place = kept(store.data.as_deref().ok_or(UNAVAILABLE)?, file)?;
    let known: Option<bool> =
        sqlx::query_scalar("SELECT used FROM command_secret_places WHERE path=?")
            .bind(&place)
            .fetch_optional(store.readers())
            .await?;
    if known.is_none_or(|known| used && !known) {
        store
            .write(Mutation::SecretPlace(place.clone(), used))
            .await?;
    }
    Ok(place)
}

/// Whether credentials are or were being written there: the file, the writers' lock, which nothing removes, or a
/// write that was not finished. A folder without any of them is not the one that was used, whatever its name.
fn traces(file: &Path) -> Result<bool> {
    for name in [FILE, LOCK, STAGED] {
        match file.with_file_name(name).symlink_metadata() {
            Ok(_) => return Ok(true),
            Err(error) if error.kind() == ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
    }
    Ok(false)
}

/// List every place this start could mean: the present one, those beside the model files that yuki.toml and the
/// environment name, which need not be the same, and the ones a deployment has before and after an upgrade.
pub(crate) async fn find(store: &Store, profiles: [Option<&Path>; 2]) -> Result<()> {
    let data = store.data.clone().ok_or(UNAVAILABLE)?;
    let current = store.command_secrets.clone().ok_or(UNAVAILABLE)?;
    let settings = data.parent().unwrap_or(&data).join("webui-config");
    let mut files = vec![
        current.to_path_buf(),
        settings.join(FILE),
        settings.join("yuki-core").join(FILE),
    ];
    for named in profiles.into_iter().flatten() {
        files.push(std::path::absolute(data.join(named).with_file_name(FILE))?);
    }
    for file in files {
        // One that cannot be looked at may hold something.
        note(store, &file, traces(&file).unwrap_or(true)).await?;
    }
    Ok(())
}

async fn places(store: &Store) -> Result<Vec<Place>> {
    let current = store.command_secrets.clone().ok_or(UNAVAILABLE)?;
    let data = store.data.as_deref().ok_or(UNAVAILABLE)?;
    let deployment = data.parent().unwrap_or(data);
    let listed: Vec<(String, bool)> =
        sqlx::query_as("SELECT path,used FROM command_secret_places ORDER BY path")
            .fetch_all(store.readers())
            .await?;
    let mut places: Vec<Place> = listed
        .into_iter()
        .map(|(kept, used)| Place {
            file: kept
                .strip_prefix("../")
                .map_or_else(|| PathBuf::from(&kept), |below| deployment.join(below)),
            kept,
            used,
        })
        .collect();
    let present = kept(data, &current)?;
    if places.iter().all(|place| place.kept != present) {
        places.push(Place {
            kept: present,
            file: current.to_path_buf(),
            used: false,
        });
    }
    Ok(places)
}

/// Mark the listed places that were used since they were last looked at.
async fn look(store: &Store) -> Result<()> {
    for place in places(store).await? {
        if !place.used && traces(&place.file).unwrap_or(true) {
            note(store, &place.file, true).await?;
        }
    }
    Ok(())
}

/// Whether a forget or a deletion still has a place to go to.
async fn due(store: &Store) -> Result<bool> {
    look(store).await?;
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM pending_secret_erasures) OR EXISTS(SELECT 1 FROM pending_secret_deletes)",
    )
    .fetch_one(store.readers())
    .await?)
}

/// Take every forgotten person's entries and every deleted name out of all places, also what was stored while the
/// person was being forgotten, then settle the rows read before the files were. One place that cannot be cleared
/// keeps them all.
pub(crate) async fn clear(store: &Store) -> Result<()> {
    match remaining(store).await?[..] {
        [] => Ok(()),
        _ => Err(UNAVAILABLE.into()),
    }
}

/// Clear every place, and name those that could not be.
async fn remaining(store: &Store) -> Result<Vec<PathBuf>> {
    look(store).await?;
    let settled = pending(store).await?;
    let mut left = Vec::new();
    for place in places(store).await? {
        if settle(store, &place).await.is_err() {
            left.push(place.file);
        }
    }
    if left.is_empty() && !settled.is_empty() {
        store.write(Mutation::SecretsErased(settled)).await?;
    }
    Ok(left)
}

/// Clear one place. Says whether a deleted name was there.
async fn settle(store: &Store, place: &Place) -> Result<bool> {
    if !traces(&place.file)? {
        // It may only be unmounted, so what it held is not known.
        return if place.used {
            Err(UNAVAILABLE.into())
        } else {
            Ok(false)
        };
    }
    let held = enter(&place.file).await?;
    let removed = catch_up(store, &place.kept, &place.file).await?;
    let file = place.file.clone();
    tokio::task::spawn_blocking(move || {
        let done = abandoned(&file);
        drop(held);
        done
    })
    .await??;
    Ok(removed)
}

/// The writers' lock of a place.
async fn enter(file: &Path) -> Result<File> {
    let lock = file.with_file_name(LOCK);
    tokio::task::spawn_blocking(move || hold(&lock)).await?
}

/// With the lock held: whatever is due in this place. The rows are read under the lock, so a name saved again
/// since is not among them.
async fn catch_up(store: &Store, place: &str, file: &Path) -> Result<bool> {
    let forgotten: HashSet<String> = sqlx::query_scalar("SELECT person FROM forgotten_people")
        .fetch_all(store.readers())
        .await?
        .into_iter()
        .collect();
    let deleted: Vec<(String, String)> =
        sqlx::query_as("SELECT person,name FROM pending_secret_deletes WHERE place=?")
            .bind(place)
            .fetch_all(store.readers())
            .await?;
    let (file, names) = (file.to_owned(), deleted.clone());
    let removed = tokio::task::spawn_blocking(move || purge(&file, &forgotten, &names)).await??;
    if !deleted.is_empty() {
        store
            .write(Mutation::SecretNamesGone(place.to_owned(), deleted))
            .await?;
    }
    Ok(removed)
}

/// Delete a name of `owners`, one person and the people merged into them, wherever it was ever saved. What cannot
/// be done now is on record first and is done later. Says whether one was removed, and how many places are left.
pub(crate) async fn delete(store: &Store, owners: &[String], name: &str) -> Result<(bool, usize)> {
    look(store).await?;
    let places: Vec<Place> = places(store)
        .await?
        .into_iter()
        .filter(|place| place.used)
        .collect();
    let mut rows = Vec::new();
    for place in &places {
        for owner in owners {
            rows.push((place.kept.clone(), owner.clone(), name.to_owned()));
        }
    }
    store.write(Mutation::SecretNames(rows)).await?;
    let (mut removed, mut left) = (false, 0);
    for place in &places {
        match settle(store, place).await {
            Ok(found) => removed |= found,
            Err(_) => left += 1,
        }
    }
    Ok((removed, left))
}

/// Whether `owners` have this name in any place that can be read.
pub(crate) async fn saved(store: &Store, owners: &[String], name: &str) -> Result<bool> {
    let places = places(store).await?;
    let (owners, name) = (owners.to_vec(), name.to_owned());
    Ok(tokio::task::spawn_blocking(move || {
        places
            .iter()
            .any(|place| names(&place.file, &owners).is_ok_and(|found| found.contains_key(&name)))
    })
    .await?)
}

/// A place an operator says is gone for good, with everything it held. One that is there is cleared, never dropped.
pub(super) async fn gone(store: &Store, path: &str) -> Result<Value> {
    let file = std::path::absolute(path)?;
    let place = places(store)
        .await?
        .into_iter()
        .find(|place| place.file == file)
        .ok_or("not_found")?;
    if traces(&file)? {
        return Err("secret_place_in_use".into());
    }
    store.write(Mutation::SecretPlaceGone(place.kept)).await?;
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
    let held = enter(&path).await.map_err(|_| "secret_unavailable")?;
    // Before the first byte: a stop after the write must not leave a place nobody clears.
    let place = note(store, &path, true).await?;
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
    // An open deletion is of the value before this one.
    catch_up(store, &place, &path)
        .await
        .map_err(|_| "secret_unavailable")?;
    let (name, value) = (name.to_owned(), value.to_owned());
    tokio::task::spawn_blocking(move || {
        let written = put(&path, &owners, &name, &value);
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
fn put(path: &Path, owners: &[String], name: &str, value: &str) -> Result<()> {
    let folder = path.parent().ok_or(UNAVAILABLE)?;
    let root = Root::open(&folder.canonicalize()?)?;
    let mut entries: Map<String, Value> = match root.private_snapshot_optional(FILE)? {
        Some(current) if !current.data.is_empty() => {
            serde_json::from_slice(&current.data).map_err(|_| UNAVAILABLE)?
        }
        _ => Map::new(),
    };
    for owner in owners {
        if let Some(saved) = entries.get_mut(owner).and_then(Value::as_object_mut) {
            saved.remove(name);
        }
    }
    entries
        .entry(owners.first().ok_or(UNAVAILABLE)?.clone())
        .or_insert_with(|| json!({}))
        .as_object_mut()
        .ok_or(UNAVAILABLE)?
        .insert(name.to_owned(), json!({"value":value}));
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
    if traces(&path)? {
        note(store, &path, true).await?;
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
                    eprintln!("forgotten people's command secrets are not cleared yet; retrying");
                }
                reported = due;
            }
            tokio::time::sleep(RETRY).await;
            due = due || self::due(&store).await.is_ok_and(|open| open);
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
        let saved = entries.get(owner).and_then(Value::as_object);
        for (name, saved) in saved.into_iter().flatten() {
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

/// With the lock held: forgotten people's entries and deleted names go, the unfinished write first. Says whether a
/// deleted name was there.
fn purge(path: &Path, forgotten: &HashSet<String>, deleted: &[(String, String)]) -> Result<bool> {
    let folder = path.parent().ok_or(UNAVAILABLE)?;
    let root = Root::open(&folder.canonicalize()?)?;
    match folder.join(STAGED).symlink_metadata() {
        Ok(_) => {
            root.unlink(STAGED)?;
            root.sync()?;
        }
        Err(error) if error.kind() == ErrorKind::NotFound => {}
        Err(error) => return Err(error.into()),
    }
    let Some(current) = root.snapshot_optional(FILE)? else {
        return Ok(false);
    };
    if current.data.is_empty() {
        return Ok(false);
    }
    let mut entries: Map<String, Value> =
        serde_json::from_slice(&current.data).map_err(|_| UNAVAILABLE)?;
    let before = entries.len();
    entries.retain(|owner, _| !forgotten.contains(owner));
    let mut removed = false;
    for (owner, name) in deleted {
        if let Some(saved) = entries.get_mut(owner).and_then(Value::as_object_mut) {
            removed |= saved.remove(name).is_some();
            if saved.is_empty() {
                entries.remove(owner);
            }
        }
    }
    if removed || entries.len() != before {
        root.stage(STAGED, &serde_json::to_vec(&entries)?)?;
        root.replace(STAGED, FILE)?;
    }
    Ok(removed)
}

/// Remove what a killed writer of an earlier version left, which may hold the whole file. A new one may be the
/// model settings being written now, so the place waits for it.
fn abandoned(path: &Path) -> Result<()> {
    let folder = path.parent().ok_or(UNAVAILABLE)?;
    let mut found = false;
    for item in std::fs::read_dir(folder)? {
        let item = item?;
        if !item.file_name().to_string_lossy().starts_with(UNFINISHED) {
            continue;
        }
        let age = item.metadata()?.modified()?.elapsed().unwrap_or_default();
        if age < ABANDONED {
            return Err(UNAVAILABLE.into());
        }
        std::fs::remove_file(item.path())?;
        found = true;
    }
    if found {
        Root::open(&folder.canonicalize()?)?.sync()?;
    }
    Ok(())
}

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

    /// What a place goes through, without the database that says what is due.
    fn clear(
        path: &Path,
        forgotten: &HashSet<String>,
        deleted: &[(String, String)],
    ) -> Result<bool> {
        if !traces(path)? {
            return Ok(false);
        }
        let _held = hold(&path.with_file_name(LOCK))?;
        let removed = purge(path, forgotten, deleted)?;
        abandoned(path)?;
        Ok(removed)
    }
    fn erase(path: &Path, forgotten: &HashSet<String>) -> Result<()> {
        clear(path, forgotten, &[]).map(drop)
    }
    fn remove(path: &Path, owners: &[String], name: &str) -> Result<bool> {
        let deleted: Vec<_> = owners
            .iter()
            .map(|o| (o.clone(), name.to_owned()))
            .collect();
        clear(path, &HashSet::new(), &deleted)
    }

    #[test]
    fn an_unfinished_write_goes_whatever_the_file_beside_it_holds() {
        let folder =
            std::env::temp_dir().join(format!("yuki-secret-unfinished-{}", std::process::id()));
        let path = folder.join(FILE);
        let forgotten = HashSet::from(["gone".to_owned()]);
        let private = r#"{"gone":{"KEY":{"value":"private"}}}"#;
        for present in [None, Some(""), Some(r#"{"stays":{}}"#)] {
            std::fs::create_dir(&folder).unwrap();
            if let Some(present) = present {
                std::fs::write(&path, present).unwrap();
            }
            std::fs::write(folder.join(STAGED), private).unwrap();
            let temporary = folder.join(format!("{UNFINISHED}x"));
            std::fs::write(&temporary, private).unwrap();
            assert!(erase(&path, &forgotten).is_err(), "it may be written now");
            assert!(!folder.join(STAGED).exists());
            let old = std::time::SystemTime::now() - 2 * ABANDONED;
            let file = File::options().write(true).open(&temporary).unwrap();
            file.set_modified(old).unwrap();
            erase(&path, &forgotten).unwrap();
            assert!(!temporary.exists());
            assert_eq!(std::fs::read_to_string(&path).ok().as_deref(), present);
            std::fs::remove_dir_all(&folder).unwrap();
        }
    }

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
