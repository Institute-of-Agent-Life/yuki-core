//! Forgotten people's command credentials. `yuki secret` and the sandbox Manager keep every person's in one
//! file beside the model profiles, under one lock. The Host shares that folder and knows who was forgotten,
//! so it takes their entries out, and tries again until it has. An upgrade or a moved model file leaves the
//! earlier file behind, so the database lists every place the settings ever named. A forget and a deleted save go
//! over the whole list, each place under its lock. `yuki secret set` stores through the Host.
use crate::{
    Result,
    media::blob::Root,
    store::{Mutation, Store},
    tools::contract::Refusal,
};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sqlx::SqliteConnection;
use std::{
    collections::{BTreeMap, HashSet},
    ffi::OsString,
    fs::{File, OpenOptions, TryLockError},
    io::ErrorKind,
    path::{Component, Path, PathBuf},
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
/// configuration, or else the image. An upgrade gives the Host a model file of its own in another folder and
/// moves no credential, so deploy/start.sh then also names the operator's own model file, and that one counts.
pub(crate) fn location(data: &Path, configured: Option<&Path>) -> Result<PathBuf> {
    let named = ["YUKI_COMMAND_SECRETS_BESIDE", "MODEL_PROFILES_FILE"].map(std::env::var_os);
    located(named, data, configured)
}
fn located(
    named: [Option<OsString>; 2],
    data: &Path,
    configured: Option<&Path>,
) -> Result<PathBuf> {
    let profiles = named
        .into_iter()
        .flatten()
        .find(|name| !name.is_empty())
        .map(PathBuf::from)
        .or_else(|| configured.map(|name| data.join(name)))
        .unwrap_or_else(|| "webui-config/model_profiles.toml".into());
    Ok(std::path::absolute(profiles.with_file_name(FILE))?)
}

pub(crate) async fn pending(store: &Store) -> Result<Vec<String>> {
    Ok(
        sqlx::query_scalar("SELECT DISTINCT person FROM pending_secret_erasures ORDER BY person")
            .fetch_all(store.readers())
            .await?,
    )
}

/// A path as the database keeps it: from the data directory when it is in the same deployment, which may
/// be moved whole.
fn kept(data: &Path, file: &Path) -> Result<String> {
    let deployment = data.parent().unwrap_or(data);
    let below = file.strip_prefix(deployment).ok().or_else(|| {
        let real = deployment.canonicalize().ok()?;
        file.strip_prefix(real).ok()
    });
    let place = below.map_or_else(|| file.to_owned(), |below| Path::new("..").join(below));
    Ok(place.to_str().ok_or(UNAVAILABLE)?.to_owned())
}

/// The real path of a file whose folder may be missing: links are followed as far as there are any.
fn real(file: &Path) -> PathBuf {
    let (mut at, mut rest) = (file, Vec::new());
    let mut path = loop {
        if let Ok(found) = at.canonicalize()
            && !rest.is_empty()
        {
            break found;
        }
        match (at.parent(), at.components().next_back()) {
            (Some(above), Some(last)) => {
                rest.push(last);
                at = above;
            }
            _ => return file.to_owned(),
        }
    };
    for part in rest.into_iter().rev() {
        if part == Component::ParentDir {
            path.pop();
        } else {
            path.push(part);
        }
    }
    path
}

/// The place a file belongs to and the spelling given for it. Links and `..` lead to the one place their folder
/// is. A folder that cannot be found is the place it was the last time under that spelling.
async fn identity(store: &Store, file: &Path) -> Result<(String, String)> {
    let data = store.data.as_deref().ok_or(UNAVAILABLE)?;
    let spelling = kept(data, file)?;
    if file
        .parent()
        .is_none_or(|folder| folder.canonicalize().is_err())
    {
        let known: Option<String> = sqlx::query_scalar(
            "SELECT path FROM command_secret_places WHERE path=?1
             UNION ALL SELECT place FROM command_secret_aliases WHERE spelling=?1",
        )
        .bind(&spelling)
        .fetch_optional(store.readers())
        .await?;
        if let Some(place) = known {
            return Ok((place, spelling));
        }
    }
    Ok((kept(data, &real(file))?, spelling))
}

/// One place of the list.
struct Place {
    /// As the database keeps it.
    kept: String,
    file: PathBuf,
    /// Whether credentials are known to have been there.
    used: bool,
}

/// List a place under its real folder, and join to it the row its spelling had. One that is found to be used may
/// hold people forgotten and names deleted long ago, so those are open again there.
async fn note(store: &Store, file: &Path, used: bool) -> Result<String> {
    let (place, spelling) = identity(store, file).await?;
    let known: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM command_secret_places WHERE path=?1 AND used>=?3)
         AND (?1=?2 OR EXISTS(SELECT 1 FROM command_secret_aliases WHERE spelling=?2 AND place=?1))",
    )
    .bind(&place)
    .bind(&spelling)
    .bind(used)
    .fetch_one(store.readers())
    .await?;
    if !known {
        let place = place.clone();
        store
            .write(Mutation::SecretPlace {
                place,
                spelling,
                used,
            })
            .await?;
    }
    Ok(place)
}

/// `note` in the writer. A place that becomes used here gets every open deletion too: whatever it holds is older
/// than its first save through the Host. So the rows of a joined spelling are not needed any more.
pub(crate) async fn list(
    conn: &mut SqliteConnection,
    place: &str,
    spelling: &str,
    used: bool,
) -> Result<()> {
    sqlx::query("DELETE FROM command_secret_aliases WHERE spelling=?")
        .bind(place)
        .execute(&mut *conn)
        .await?;
    let used: bool = sqlx::query_scalar(
        "SELECT ?2 OR EXISTS(SELECT 1 FROM command_secret_places WHERE path=?1 AND used)",
    )
    .bind(spelling)
    .bind(used)
    .fetch_one(&mut *conn)
    .await?;
    let changed = sqlx::query(
        "INSERT INTO command_secret_places(path,used) VALUES(?,?)
         ON CONFLICT(path) DO UPDATE SET used=1 WHERE excluded.used AND NOT command_secret_places.used",
    )
    .bind(place)
    .bind(used)
    .execute(&mut *conn)
    .await?
    .rows_affected();
    if used && changed == 1 {
        sqlx::query("INSERT OR IGNORE INTO pending_secret_erasures(place,person) SELECT ?,person FROM forgotten_people")
            .bind(place)
            .execute(&mut *conn)
            .await?;
        sqlx::query(
            "INSERT OR IGNORE INTO pending_secret_deletes(place,person,name)
             SELECT ?,person,name FROM pending_secret_deletes",
        )
        .bind(place)
        .execute(&mut *conn)
        .await?;
    }
    if spelling != place {
        sqlx::query("UPDATE command_secret_aliases SET place=? WHERE place=?")
            .bind(place)
            .bind(spelling)
            .execute(&mut *conn)
            .await?;
        sqlx::query("DELETE FROM command_secret_places WHERE path=?")
            .bind(spelling)
            .execute(&mut *conn)
            .await?;
        sqlx::query(
            "INSERT INTO command_secret_aliases(spelling,place) VALUES(?,?)
             ON CONFLICT(spelling) DO UPDATE SET place=excluded.place",
        )
        .bind(spelling)
        .bind(place)
        .execute(conn)
        .await?;
    }
    Ok(())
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
    let (present, _) = identity(store, &current).await?;
    if places.iter().all(|place| place.kept != present) {
        places.push(Place {
            kept: present,
            file: current.to_path_buf(),
            used: false,
        });
    }
    Ok(places)
}

/// Mark the listed places that were used since they were last looked at, and join those that turn out to be one.
async fn look(store: &Store) -> Result<()> {
    for place in places(store).await? {
        let found = !place.used && traces(&place.file).unwrap_or(true);
        if found || identity(store, &place.file).await?.0 != place.kept {
            note(store, &place.file, place.used || found).await?;
        }
    }
    Ok(())
}

/// Whether a forget or a deletion still has a place to go to.
async fn due(store: &Store) -> Result<bool> {
    look(store).await?;
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM pending_secret_erasures) OR EXISTS(SELECT 1 FROM secret_removals)
         OR EXISTS(SELECT 1 FROM pending_secret_deletes)",
    )
    .fetch_one(store.readers())
    .await?)
}

/// What was deleted and may still be in the file of one place. It is nobody's to use.
#[derive(Default)]
pub(crate) struct Removed {
    /// The ids of saves.
    ids: HashSet<String>,
    /// Person and name, where the place could not be read when they were deleted. A save there settles these
    /// first, so what is under such a name was saved before the delete.
    names: HashSet<(String, String)>,
}
impl Removed {
    fn lives(&self, owner: &str, name: &str, saved: &Value) -> bool {
        saved["id"].as_str().is_none_or(|id| !self.ids.contains(id))
            && (self.names.is_empty() || !self.names.contains(&(owner.to_owned(), name.to_owned())))
    }
}

/// What was deleted in the present place.
pub(crate) async fn removed(store: &Store) -> Result<Removed> {
    let current = store.command_secrets.clone().ok_or(UNAVAILABLE)?;
    let (place, _) = identity(store, &current).await?;
    removed_at(store, &place).await
}
async fn removed_at(store: &Store, place: &str) -> Result<Removed> {
    let ids: Vec<String> = sqlx::query_scalar("SELECT id FROM secret_removals")
        .fetch_all(store.readers())
        .await?;
    let names: Vec<(String, String)> =
        sqlx::query_as("SELECT person,name FROM pending_secret_deletes WHERE place=?")
            .bind(place)
            .fetch_all(store.readers())
            .await?;
    Ok(Removed {
        ids: ids.into_iter().collect(),
        names: names.into_iter().collect(),
    })
}

/// What a delete means, found before its command's transaction.
#[derive(Serialize, Deserialize)]
pub struct Saves {
    owners: Vec<String>,
    name: String,
    /// The saves in the places that can be read.
    ids: Vec<String>,
    /// Those places.
    read: Vec<String>,
}

/// What `owners` saved under one name, in every place. What was saved before ids were kept gets one now.
pub(crate) async fn saves(store: &Store, owners: &[String], name: &str) -> Result<Saves> {
    look(store).await?;
    let fresh = crate::identity::new_id(&mut *store.readers().acquire().await?).await?;
    let places = places(store).await?;
    let mut saves = Saves {
        owners: owners.to_vec(),
        name: name.to_owned(),
        ids: Vec::new(),
        read: Vec::new(),
    };
    Ok(tokio::task::spawn_blocking(move || {
        for place in places.into_iter().filter(|place| place.used) {
            if let Ok(ids) = named(&place.file, &saves.owners, &saves.name, &fresh) {
                saves.ids.extend(ids);
                saves.read.push(place.kept);
            }
        }
        saves
    })
    .await?)
}
fn named(path: &Path, owners: &[String], name: &str, fresh: &str) -> Result<Vec<String>> {
    let _held = hold(path, false)?;
    let mut ids = Vec::new();
    rewrite(path, |entries| {
        let mut changed = false;
        for owner in owners {
            if let Some(saved) = entries
                .get_mut(owner)
                .and_then(|saved| saved.get_mut(name))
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
    Ok(ids)
}

/// Delete saves, in the transaction of the command that asked. The name stays open in every used place on the list
/// now that was not read. Says whether one was there until now, and whether such a place is left.
pub(crate) async fn delete(conn: &mut SqliteConnection, saves: &Saves) -> Result<(bool, bool)> {
    let deleted =
        sqlx::query("INSERT OR IGNORE INTO secret_removals SELECT value FROM json_each(?)")
            .bind(serde_json::to_string(&saves.ids)?)
            .execute(&mut *conn)
            .await?
            .rows_affected()
            > 0;
    if !valid_name(&saves.name) {
        return Ok((deleted, false));
    }
    let read = serde_json::to_string(&saves.read)?;
    sqlx::query(
        "INSERT OR IGNORE INTO pending_secret_deletes(place,person,name)
         SELECT p.path,o.value,?3 FROM command_secret_places p,json_each(?2) o
         WHERE p.used AND p.path NOT IN(SELECT value FROM json_each(?1))",
    )
    .bind(&read)
    .bind(serde_json::to_string(&saves.owners)?)
    .bind(&saves.name)
    .execute(&mut *conn)
    .await?;
    let unread = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM command_secret_places
         WHERE used AND path NOT IN(SELECT value FROM json_each(?)))",
    )
    .bind(read)
    .fetch_one(conn)
    .await?;
    Ok((deleted, unread))
}

/// Take every forgotten person's entries and every deleted save out of all places, also what was stored while the
/// person was being forgotten. Each place settles the rows read before its file was; the ids of deleted saves stay
/// until every used place was checked for them.
pub(crate) async fn clear(store: &Store) -> Result<()> {
    match remaining(store).await?[..] {
        [] => Ok(()),
        _ => Err(UNAVAILABLE.into()),
    }
}

/// Clear every place, and name those that could not be.
async fn remaining(store: &Store) -> Result<Vec<PathBuf>> {
    look(store).await?;
    let ids: Vec<String> = removed(store).await?.ids.into_iter().collect();
    let (mut left, mut checked) = (Vec::new(), Vec::new());
    for place in places(store).await? {
        match settle(store, &place).await {
            Ok(()) if place.used => checked.push(place.kept),
            Ok(()) => {}
            Err(_) => left.push(place.file),
        }
    }
    if left.is_empty() && !ids.is_empty() {
        store
            .write(Mutation::SecretsRemoved { ids, checked })
            .await?;
    }
    Ok(left)
}

/// Clear one place.
async fn settle(store: &Store, place: &Place) -> Result<()> {
    if !place.used {
        let people = owed(store, &place.kept).await?;
        if traces(&place.file)? {
            return Err(UNAVAILABLE.into());
        }
        return settled(store, place, people, Vec::new()).await;
    }
    let held = enter(&place.file, false).await?;
    let done = catch_up(store, place).await;
    drop(held);
    done
}

/// The forgotten people a place was not checked for yet.
async fn owed(store: &Store, place: &str) -> Result<Vec<String>> {
    Ok(
        sqlx::query_scalar("SELECT person FROM pending_secret_erasures WHERE place=?")
            .bind(place)
            .fetch_all(store.readers())
            .await?,
    )
}

/// These rows are done in this place. For one that held nothing they are, unless it is used by now.
async fn settled(
    store: &Store,
    place: &Place,
    people: Vec<String>,
    names: Vec<(String, String)>,
) -> Result<()> {
    if !(people.is_empty() && names.is_empty()) {
        store
            .write(Mutation::SecretPlaceSettled {
                place: place.kept.clone(),
                used: place.used,
                people,
                names,
            })
            .await?;
    }
    Ok(())
}

/// The writers' lock of a place.
async fn enter(file: &Path, begins: bool) -> Result<File> {
    let file = file.to_owned();
    tokio::task::spawn_blocking(move || hold(&file, begins)).await?
}

/// With the lock held: whatever is due in this place. The rows are read under the lock and a save comes here
/// first, so a name on them is never one that was saved after its delete. They are settled only when no file of
/// the place has any of it.
async fn catch_up(store: &Store, place: &Place) -> Result<()> {
    let people = owed(store, &place.kept).await?;
    let forgotten: HashSet<String> = sqlx::query_scalar("SELECT person FROM forgotten_people")
        .fetch_all(store.readers())
        .await?
        .into_iter()
        .collect();
    let removed = removed_at(store, &place.kept).await?;
    let names: Vec<_> = removed.names.iter().cloned().collect();
    let file = place.file.clone();
    tokio::task::spawn_blocking(move || {
        erase(&file, &forgotten, &removed)?;
        abandoned(&file)
    })
    .await??;
    settled(store, place, people, names).await
}

/// A place an operator says is gone for good, with everything it held. One that is there is cleared, never dropped.
pub(super) async fn gone(store: &Store, path: &str) -> Result<Value> {
    look(store).await?;
    let (named, spelling) = identity(store, &std::path::absolute(path)?).await?;
    let places = places(store).await?;
    let place = [named, spelling]
        .iter()
        .find_map(|name| places.iter().find(|place| place.kept == *name))
        .ok_or("not_found")?;
    if traces(&place.file)? {
        return Err("secret_place_in_use".into());
    }
    store
        .write(Mutation::SecretPlaceGone(place.kept.clone()))
        .await?;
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
/// this. What is due is settled before the person is looked up. In the other order a forget in between would be
/// settled there, and this value be written after it. The refusals are upstream's codes and repeat nothing.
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
    look(store).await?;
    let (named, _) = identity(store, &path).await?;
    // Only a place that was never used may be empty. A used one without its files is away.
    let begins = places(store)
        .await?
        .iter()
        .all(|place| place.kept != named || !place.used);
    let held = enter(&path, begins)
        .await
        .map_err(|_| "secret_unavailable")?;
    // Before the first byte: a stop after the write must not leave a place nobody clears.
    let place = Place {
        kept: note(store, &path, true).await?,
        file: path.to_path_buf(),
        used: true,
    };
    // An open deletion is of the value before this one.
    catch_up(store, &place)
        .await
        .map_err(|_| "secret_unavailable")?;
    let owners: Option<String> = sqlx::query_scalar(
        "SELECT (SELECT json_group_array(id) FROM (SELECT id,id<>r.id AS child FROM persons WHERE id=r.id OR current_root=r.id ORDER BY child,id))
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
    // A `yuki` of an earlier version writes the file itself and asks for this afterwards; the look finds it.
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
            due = due || self::due(&store).await.is_ok_and(|open| open);
        }
    })
}

/// What `owners`, one person and the people merged into them, saved: each name and when a command last used
/// it. The values stay in the file.
pub(crate) fn names(
    path: &Path,
    owners: &[String],
    removed: &Removed,
) -> Result<BTreeMap<String, Option<String>>> {
    let entries = read(path)?;
    let mut found = BTreeMap::new();
    // The person's own entry is read last, so it wins over one a merge brought.
    for owner in owners.iter().rev() {
        let saved = entries.get(owner).and_then(Value::as_object);
        let lives = |(name, saved): &(&String, &Value)| removed.lives(owner, name, saved);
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

/// With the lock held: forgotten people's entries and deleted saves go.
fn erase(path: &Path, forgotten: &HashSet<String>, removed: &Removed) -> Result<()> {
    rewrite(path, |entries| {
        let mut changed = false;
        entries.retain(|owner, saved| {
            let held = saved.as_object().map_or(0, Map::len);
            if let Some(saved) = saved.as_object_mut() {
                saved.retain(|name, one| removed.lives(owner, name, one));
            }
            let left = saved.as_object().map_or(0, Map::len);
            let stays = !forgotten.contains(owner) && (left > 0 || held == 0);
            changed |= !stays || left < held;
            stays
        });
        changed
    })
}

/// With the lock held: change a file, if it is there and `change` says that it did. A write that was not finished
/// goes first, whatever the file holds.
fn rewrite(path: &Path, change: impl FnOnce(&mut Map<String, Value>) -> bool) -> Result<()> {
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
    root.stage(STAGED, &serde_json::to_vec(&entries)?)?;
    root.replace(STAGED, FILE)
}

/// Remove what a killed writer of an earlier version left, which may hold the whole file. The Bot wrote its other
/// settings under such names too, so one that does not show the form of this file is somebody else's and stays.
/// A new one may be written now, so the place waits for it.
fn abandoned(path: &Path) -> Result<()> {
    let folder = path.parent().ok_or(UNAVAILABLE)?;
    let mut found = false;
    for item in std::fs::read_dir(folder)? {
        let item = item?;
        let about = item.metadata()?;
        if !item.file_name().to_string_lossy().starts_with(UNFINISHED)
            || !about.is_file()
            || !credentials(&std::fs::read(item.path())?)
        {
            continue;
        }
        if about.modified()?.elapsed().unwrap_or_default() < ABANDONED {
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

/// Whether these are the bytes of a credentials file: people, each with values under valid names. One that was cut
/// off is known by the person it begins with.
fn credentials(bytes: &[u8]) -> bool {
    let Ok(whole) = serde_json::from_slice::<Value>(bytes) else {
        let first = bytes.strip_prefix(b"{\"").and_then(|rest| rest.get(..38));
        return first
            .and_then(|first| first.strip_suffix(b"\":"))
            .is_some_and(|id| id.iter().all(|c| c.is_ascii_hexdigit() || *c == b'-'));
    };
    let mut any = false;
    for names in whole.as_object().into_iter().flat_map(Map::values) {
        let Some(names) = names.as_object() else {
            return false;
        };
        for (name, saved) in names {
            if !valid_name(name) || !saved["value"].is_string() {
                return false;
            }
            any = true;
        }
    }
    any
}

/// The values `owners`, one person and the people merged into them, saved under `names`, each marked as
/// used now. No refusal quotes a value.
pub(crate) fn resolve(
    path: &Path,
    owners: &[String],
    names: &[String],
    now: &str,
    removed: &Removed,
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
    removed: &Removed,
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
    if !traces(path)? {
        return Err(missing(names.first().ok_or(UNAVAILABLE)?).into());
    }
    let root = Root::open(&folder.canonicalize()?)?;
    let _held = hold(path, false)?;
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
                    .is_some_and(|saved| removed.lives(owner, name, saved))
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

/// The writers' lock of the place of `path`, held for one read and one write of a small file. Unless a place
/// `begins` here, nothing makes the lock of one that shows no other trace: it would say that the place is back.
fn hold(path: &Path, begins: bool) -> Result<File> {
    let lock = path.with_file_name(LOCK);
    let mut options = OpenOptions::new();
    options.read(true).write(true).truncate(false);
    let file = match options.open(&lock) {
        Err(error) if error.kind() == ErrorKind::NotFound => {
            if !begins && !traces(path)? {
                return Err(UNAVAILABLE.into());
            }
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                options.mode(0o660);
            }
            let file = options.create(true).open(&lock)?;
            // The place may have gone since it was looked at, and this lock be in the empty folder under it.
            if !begins
                && [FILE, STAGED]
                    .iter()
                    .all(|name| path.with_file_name(name).symlink_metadata().is_err())
            {
                std::fs::remove_file(&lock)?;
                return Err(UNAVAILABLE.into());
            }
            file
        }
        file => file?,
    };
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

    /// What a place goes through, without the database that says what is due. Says whether the file changed.
    fn clear(path: &Path, forgotten: &HashSet<String>, removed: &Removed) -> Result<bool> {
        if !traces(path)? {
            return Ok(false);
        }
        let _held = hold(path, false)?;
        let before = std::fs::read(path).ok();
        super::erase(path, forgotten, removed)?;
        abandoned(path)?;
        Ok(std::fs::read(path).ok() != before)
    }
    fn erase(path: &Path, forgotten: &HashSet<String>) -> Result<()> {
        clear(path, forgotten, &Removed::default()).map(drop)
    }
    fn deleted(owners: &[String], name: &str) -> Removed {
        let names = owners.iter().map(|o| (o.clone(), name.to_owned()));
        Removed {
            ids: HashSet::new(),
            names: names.collect(),
        }
    }

    const ME: &str = "00000000-0000-4000-8000-000000000001";

    /// A deployment with one person, whose credentials are beside `now/model_profiles.toml`.
    struct Deployment {
        root: PathBuf,
        store: Store,
        db: SqliteConnection,
    }
    impl Deployment {
        async fn new(name: &str) -> Self {
            let folder = format!("yuki-secret-deployment-{name}-{}", std::process::id());
            let root = std::env::temp_dir().join(folder);
            for below in ["data", "now", "former"] {
                std::fs::create_dir_all(root.join(below)).unwrap();
            }
            let data = root.join("data");
            crate::store::bootstrap(&data).await.unwrap();
            let owner = crate::config::Owner::acquire(&data).unwrap();
            let mut store = Store::open(&owner).await.unwrap();
            store.command_secrets = Some(root.join("now").join(FILE).into());
            store.data = Some(data.as_path().into());
            let options = sqlx::sqlite::SqliteConnectOptions::new()
                .filename(data.join("core.sqlite"))
                .foreign_keys(true);
            let mut db = <SqliteConnection as sqlx::Connection>::connect_with(&options)
                .await
                .unwrap();
            sqlx::query("INSERT INTO persons(id) VALUES(?)")
                .bind(ME)
                .execute(&mut db)
                .await
                .unwrap();
            Self { root, store, db }
        }
        fn file(&self, folder: &str) -> PathBuf {
            self.root.join(folder).join(FILE)
        }
        async fn listed(&self) -> Vec<String> {
            let places = places(&self.store).await.unwrap();
            places.into_iter().map(|place| place.kept).collect()
        }
        fn end(self) {
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }

    #[tokio::test]
    async fn a_save_needs_its_used_place_back() {
        let d = Deployment::new("save").await;
        save(&d.store, ME, "KEY", "a value").await.unwrap();
        std::fs::rename(d.root.join("now"), d.root.join("away")).unwrap();
        std::fs::create_dir(d.root.join("now")).unwrap();
        let refused = save(&d.store, ME, "KEY", "another").await.unwrap_err();
        assert_eq!(refused.to_string(), "secret_unavailable");
        assert!(!traces(&d.file("now")).unwrap());
        std::fs::remove_dir(d.root.join("now")).unwrap();
        std::fs::rename(d.root.join("away"), d.root.join("now")).unwrap();
        save(&d.store, ME, "KEY", "another").await.unwrap();
        d.end();
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn every_spelling_of_a_folder_is_one_place() {
        let d = Deployment::new("spelling").await;
        let store = &d.store;
        let (former, link) = (d.file("former"), d.file("link"));
        // Listed under the link while that led nowhere, then found to be the folder.
        std::os::unix::fs::symlink(d.root.join("former"), d.root.join("link")).unwrap();
        std::fs::rename(d.root.join("former"), d.root.join("away")).unwrap();
        note(store, &link, true).await.unwrap();
        assert_eq!(d.listed().await.len(), 2);
        std::fs::rename(d.root.join("away"), d.root.join("former")).unwrap();
        std::fs::write(&former, "{}").unwrap();
        let dots = d.root.join("data/../former").join(FILE);
        for spelled in [&dots, &former, &link] {
            note(store, spelled, true).await.unwrap();
        }
        let expected = [format!("../former/{FILE}"), format!("../now/{FILE}")];
        assert_eq!(d.listed().await, expected);
        // An operator may use any of them once it is away.
        for spelled in [&link, &dots, &former] {
            std::fs::rename(d.root.join("former"), d.root.join("away")).unwrap();
            gone(store, spelled.to_str().unwrap()).await.unwrap();
            assert_eq!(d.listed().await, expected[1..]);
            std::fs::rename(d.root.join("away"), d.root.join("former")).unwrap();
            note(store, &link, true).await.unwrap();
            note(store, &dots, true).await.unwrap();
        }
        d.end();
    }

    /// Forget the person as another process would, and clear nothing yet.
    async fn forget(store: &Store) {
        let forget = super::super::Action::Forget {
            key: "forget".into(),
            person: ME.into(),
        };
        store.write(Mutation::Privacy(forget)).await.unwrap();
    }

    #[tokio::test]
    async fn a_save_settles_what_is_due_before_it_looks_the_person_up() {
        let d = Deployment::new("order").await;
        save(&d.store, ME, "KEY", "a value").await.unwrap();
        forget(&d.store).await;
        assert_eq!(pending(&d.store).await.unwrap(), [ME]);
        let refused = save(&d.store, ME, "KEY", "another").await.unwrap_err();
        assert_eq!(refused.to_string(), "secret_owner_required");
        // Looked up first, the person would still be open here, and a forget in between written back.
        assert!(pending(&d.store).await.unwrap().is_empty());
        assert_eq!(std::fs::read_to_string(d.file("now")).unwrap(), "{}");
        d.end();
    }

    #[tokio::test]
    async fn a_forget_is_open_until_no_unfinished_write_has_the_person() {
        let d = Deployment::new("unfinished").await;
        save(&d.store, ME, "KEY", "a value").await.unwrap();
        let part = |name: &str| d.root.join("now").join(format!("{UNFINISHED}{name}"));
        let private = format!(r#"{{"{ME}": {{"KEY": {{"value": "a value"}}}}}}"#);
        std::fs::write(part("whole"), &private).unwrap();
        std::fs::write(part("cut"), &private[..60]).unwrap();
        // The Bot wrote its model settings and their keys under such names too.
        let others = [
            ("models", "schema_version = 3\n"),
            ("keys", r#"{"keys":{"LLM_API_KEY":"theirs"},"version":1}"#),
            ("empty", ""),
        ];
        for (name, text) in others {
            std::fs::write(part(name), text).unwrap();
        }
        let old = std::time::SystemTime::now() - 2 * ABANDONED;
        let age = |name: &str| {
            let file = File::options().write(true).open(part(name)).unwrap();
            file.set_modified(old).unwrap();
        };
        for name in ["cut", "models", "keys", "empty"] {
            age(name);
        }
        forget(&d.store).await;
        assert!(super::clear(&d.store).await.is_err());
        assert_eq!(pending(&d.store).await.unwrap(), [ME]);
        age("whole");
        super::clear(&d.store).await.unwrap();
        assert!(pending(&d.store).await.unwrap().is_empty());
        assert!(!part("whole").exists() && !part("cut").exists());
        for (name, text) in others {
            assert_eq!(std::fs::read_to_string(part(name)).unwrap(), text);
        }
        d.end();
    }

    #[test]
    fn credentials_stay_beside_the_operator_s_model_file_after_an_upgrade() {
        let data = Path::new("/srv/yuki/data");
        let new = "/srv/yuki/webui-config/yuki-core/model_profiles.toml";
        let configured = Some(Path::new("../webui-config/yuki-core/model_profiles.toml"));
        for (beside, expected) in [
            (Some("/srv/yuki/mine/models.toml"), "/srv/yuki/mine"),
            (Some(""), "/srv/yuki/webui-config/yuki-core"),
            (None, "/srv/yuki/webui-config/yuki-core"),
        ] {
            let named = [beside.map(OsString::from), Some(new.into())];
            let found = located(named, data, configured).unwrap();
            assert_eq!(found, Path::new(expected).join(FILE));
        }
    }

    #[tokio::test]
    async fn a_place_given_up_meanwhile_gets_no_open_deletion() {
        let mut d = Deployment::new("given-up").await;
        let former = d.file("former");
        note(&d.store, &former, true).await.unwrap();
        let chosen = saves(&d.store, &[ME.to_owned()], "KEY").await.unwrap();
        let open = "SELECT count(*) FROM pending_secret_deletes";
        assert_eq!(delete(&mut d.db, &chosen).await.unwrap(), (false, true));
        let rows: i64 = sqlx::query_scalar(open).fetch_one(&mut d.db).await.unwrap();
        assert_eq!(rows, 1);
        gone(&d.store, former.to_str().unwrap()).await.unwrap();
        assert_eq!(delete(&mut d.db, &chosen).await.unwrap(), (false, false));
        let rows: i64 = sqlx::query_scalar(open).fetch_one(&mut d.db).await.unwrap();
        assert_eq!(rows, 0);
        d.end();
    }

    #[tokio::test]
    async fn a_cleaning_settles_only_the_place_it_checked() {
        let d = Deployment::new("batch").await;
        let forget = super::super::Action::Forget {
            key: "forget".into(),
            person: ME.into(),
        };
        super::super::invoke(&d.store, forget).await.unwrap();
        assert!(pending(&d.store).await.unwrap().is_empty());
        let first = Place {
            kept: note(&d.store, &d.file("now"), true).await.unwrap(),
            file: d.file("now"),
            used: true,
        };
        let people = owed(&d.store, &first.kept).await.unwrap();
        assert_eq!(people, [ME]);
        // Another place turns out to be used while the first is being cleaned.
        let second = note(&d.store, &d.file("former"), true).await.unwrap();
        settled(&d.store, &first, people, Vec::new()).await.unwrap();
        assert!(owed(&d.store, &first.kept).await.unwrap().is_empty());
        assert_eq!(owed(&d.store, &second).await.unwrap(), [ME]);
        d.end();
    }

    #[test]
    fn a_used_place_that_is_away_gets_no_lock() {
        let folder = std::env::temp_dir().join(format!("yuki-secret-away-{}", std::process::id()));
        std::fs::create_dir(&folder).unwrap();
        let path = folder.join(FILE);
        let (me, wanted) = (["me".to_owned()], ["KEY".to_owned()]);
        assert!(hold(&path, false).is_err());
        assert!(named(&path, &me, "KEY", "1").is_err());
        assert!(resolve(&path, &me, &wanted, "now", &Removed::default()).is_err());
        assert!(!traces(&path).unwrap());
        // Its own file, or a first save there, is another matter.
        std::fs::write(&path, "{}").unwrap();
        drop(hold(&path, false).unwrap());
        std::fs::remove_file(&path).unwrap();
        std::fs::remove_file(folder.join(LOCK)).unwrap();
        drop(hold(&path, true).unwrap());
        assert!(traces(&path).unwrap());
        std::fs::remove_dir_all(&folder).unwrap();
    }

    #[test]
    fn a_deleted_save_is_nobody_s_before_it_leaves_the_file() {
        let folder =
            std::env::temp_dir().join(format!("yuki-secret-removed-{}", std::process::id()));
        std::fs::create_dir(&folder).unwrap();
        let path = folder.join(FILE);
        let me = ["me".to_owned()];
        put(&path, &me, "OLD", json!({"value":"without an id"})).unwrap();
        put(&path, &me, "KEY", json!({"id":"1","value":"first"})).unwrap();
        // What was saved before ids were kept gets one when it is deleted, and keeps it.
        assert_eq!(named(&path, &me, "OLD", "2").unwrap(), ["2"]);
        assert_eq!(named(&path, &me, "OLD", "3").unwrap(), ["2"]);
        let by_id = Removed {
            ids: HashSet::from(["1".to_owned()]),
            names: HashSet::new(),
        };
        for removed in [by_id, deleted(&me, "KEY")] {
            assert_eq!(names(&path, &me, &removed).unwrap().len(), 1);
            let wanted = ["KEY".to_owned()];
            let refused = resolve(&path, &me, &wanted, "now", &removed).unwrap_err();
            assert_eq!(refused.error, "secret_missing");
        }
        std::fs::remove_dir_all(&folder).unwrap();
        assert!(
            named(&path, &me, "KEY", "4").is_err(),
            "a used place that is away"
        );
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
            resolve(
                &path,
                &owners,
                &names,
                "2026-01-01T00:00:00+00:00",
                &Removed::default(),
            )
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
        put(&path, &owners[1..], "KEY", json!({"value":"earlier"})).unwrap();
        put(
            &path,
            &["other".to_owned()],
            "KEY",
            json!({"value":"theirs"}),
        )
        .unwrap();
        // What a stopped write left does not stop the next one.
        std::fs::write(folder.join(STAGED), "half").unwrap();
        put(&path, &owners, "KEY", json!({"value":"value"})).unwrap();
        let read = || std::fs::read(&path).unwrap();
        let saved: Value = serde_json::from_slice(&read()).unwrap();
        assert_eq!(
            saved,
            json!({"root":{"KEY":{"value":"value"}},"merged":{},"other":{"KEY":{"value":"theirs"}}})
        );
        let before = read();
        let full = put(&path, &owners, "KEY", json!({"value":"x".repeat(LIMIT)})).unwrap_err();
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
        let none = Removed::default();
        let family = ["root".to_owned(), "merged".to_owned()];
        assert!(names(&path, &family, &none).unwrap().is_empty());
        let root = Root::open(&folder.canonicalize().unwrap()).unwrap();
        let saved = json!({"root":{"BOTH":{"value":"mine","last_use":"now"}},
            "merged":{"BOTH":{"value":"theirs"},"TWO":{"value":"second"}},"other":{"BOTH":{"value":"third"}}});
        root.stage(STAGED, saved.to_string().as_bytes()).unwrap();
        root.replace(STAGED, FILE).unwrap();
        let both = ("BOTH".to_owned(), Some("now".to_owned()));
        assert_eq!(
            names(&path, &family, &none).unwrap(),
            BTreeMap::from([both, ("TWO".to_owned(), None)])
        );
        assert!(contains_value(&path, "a text with third in it").unwrap());
        assert!(!contains_value(&path, "a text with a fourth").unwrap());
        assert!(clear(&path, &HashSet::new(), &deleted(&family, "BOTH")).unwrap());
        assert!(!clear(&path, &HashSet::new(), &deleted(&family, "BOTH")).unwrap());
        assert_eq!(
            names(&path, &family, &none).unwrap(),
            BTreeMap::from([("TWO".to_owned(), None)])
        );
        assert_eq!(names(&path, &["other".to_owned()], &none).unwrap().len(), 1);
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
