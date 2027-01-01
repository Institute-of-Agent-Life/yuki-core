//! The one owner of each QQ Bot's connection key. A key read from the environment is fixed until
//! restart; a key file can switch while running, and only to a key whose connection proved it is
//! the Bot. Each switch moves the Bot to its next generation; a connection keeps the generation it
//! was admitted with, so its events stop counting once the Bot has moved on.
use super::Bot;
use crate::{Result, media::blob::Root};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    io::Write,
    path::Path,
    sync::Mutex,
};

pub(super) type Key = [u8; 32];

#[cfg(test)]
thread_local! {
    /// Runs once between a switch's directory check and its rename, where a test swaps the directory.
    static BEFORE_RENAME: std::cell::Cell<Option<Box<dyn FnOnce()>>> = const { std::cell::Cell::new(None) };
}

/// A key file named relative to the data directory. Its directory is opened again from the data
/// directory for each switch, one component at a time and never through a link, so a switch writes
/// the file the data directory names then, not one in a directory replaced since startup.
struct KeyFile {
    parent: Option<String>,
    name: String,
}

enum Source {
    Environment,
    File(KeyFile),
}

/// A staged key. Its rotate number names this one stage: a connection admitted under it confirms
/// or gives up this stage only, never a later stage of the same key.
struct Candidate {
    rotate: u64,
    key: Key,
    secret: String,
    /// The key file's directory, opened when the key was staged, and which directory that was.
    directory: Root,
    identity: (u64, u64),
}

struct Slot {
    source: Source,
    generation: u64,
    current: Key,
    candidate: Option<Candidate>,
    last: Option<&'static str>,
    /// The last switch renamed the new key into place, but the directory entry may not be on disk.
    warning: Option<&'static str>,
    refused: u64,
}

pub(super) enum Admission {
    Current(u64),
    /// The rotate the connection's key was staged by.
    Candidate(u64),
    Refused,
}

struct Slots {
    bots: HashMap<String, Slot>,
    rotations: u64,
}

pub(super) struct Credentials {
    data: Root,
    slots: Mutex<Slots>,
}

pub(super) fn digest(secret: &str) -> Key {
    Sha256::digest(secret.as_bytes()).into()
}

pub(super) fn same(a: &Key, b: &Key) -> bool {
    a.iter().zip(b).fold(0u8, |diff, (x, y)| diff | (x ^ y)) == 0
}

fn secret(raw: &[u8]) -> Result<String> {
    let raw = std::str::from_utf8(raw).map_err(|_| "invalid QQ key file")?;
    let secret = raw.trim();
    if secret.is_empty() || secret.len() > 4096 || secret.chars().any(char::is_control) {
        return Err("invalid QQ key file".into());
    }
    Ok(secret.to_owned())
}

/// The key in a regular file inside the data directory, read without following a link.
fn read(data: &Root, file: &str) -> Result<String> {
    let snapshot = data
        .snapshot(file)
        .map_err(|_| "QQ key file must be a regular file in the data directory")?;
    secret(&snapshot.data)
}

/// A data-directory path as its directory and its name.
fn split(file: &str) -> (Option<&str>, &str) {
    match file.rsplit_once('/') {
        Some((parent, name)) => (Some(parent), name),
        None => (None, file),
    }
}

impl KeyFile {
    fn new(file: &str) -> Self {
        let (parent, name) = split(file);
        Self {
            parent: parent.map(str::to_owned),
            name: name.to_owned(),
        }
    }

    /// The key file's directory, opened now from the data directory.
    fn directory(&self, data: &Root) -> Result<Root> {
        let directory = match &self.parent {
            Some(parent) => data.directory(parent),
            None => data.try_clone(),
        };
        directory.map_err(|_| "QQ key file must be a regular file in the data directory".into())
    }

    /// The key file's path in the data directory.
    fn path(&self) -> String {
        match &self.parent {
            Some(parent) => format!("{parent}/{}", self.name),
            None => self.name.clone(),
        }
    }

    /// Replace the key file whole: a crash leaves the old key or the new one, never a mix. The new
    /// key goes through a file this switch alone creates, private from its first byte and named
    /// apart from the key file's own name, which is gone again whatever fails before the rename.
    /// Once the rename has happened the new key is the file's; what is left to report is whether
    /// the directory entry reached the disk, and which file was committed.
    fn replace(&self, directory: &Root, secret: &str) -> Result<(bool, (u64, u64))> {
        let mut nonce = [0u8; 16];
        getrandom::fill(&mut nonce).map_err(|_| "QQ key switch nonce unavailable")?;
        let staging = format!(".{:032x}.switch", u128::from_le_bytes(nonce));
        let file = directory.create(&staging)?;
        let written = Self::write(file, secret)
            .and_then(|()| directory.file_identity(&staging))
            .and_then(|committed| {
                directory.rename(&staging, &self.name)?;
                Ok(committed)
            });
        match written {
            Ok(committed) => Ok((directory.sync().is_ok(), committed)),
            Err(error) => {
                let _ = directory.unlink(&staging);
                Err(error)
            }
        }
    }

    fn write(mut file: std::fs::File, secret: &str) -> Result<()> {
        file.write_all(secret.as_bytes())?;
        file.write_all(b"\n")?;
        file.sync_all()?;
        Ok(())
    }
}

/// Upstream's own token is read by upstream's rules; any other name is this deployment's.
fn environment(name: &str) -> Option<String> {
    let upstream = (name == super::adopt::TOKEN)
        .then(|| crate::settings::get().qq.token.clone())
        .flatten();
    upstream.or_else(|| std::env::var(name).ok())
}

impl Credentials {
    pub(super) fn load(data: &Path, bots: &[Bot]) -> Result<Self> {
        let root = Root::open(&data.canonicalize()?)?;
        let mut slots = HashMap::new();
        let mut keys = HashSet::new();
        for bot in bots {
            let (source, secret) = match (&bot.token_env, &bot.token_file) {
                (Some(name), None) => (
                    Source::Environment,
                    environment(name).ok_or("QQ token unavailable")?,
                ),
                (None, Some(file)) => {
                    let secret = read(&root, file)?;
                    (Source::File(KeyFile::new(file)), secret)
                }
                _ => return Err("a QQ Bot names exactly one of token_env and token_file".into()),
            };
            let key = digest(&secret);
            if secret.is_empty() || !keys.insert(key) {
                return Err("QQ endpoints require distinct nonempty credentials".into());
            }
            slots.insert(
                bot.self_id.clone(),
                Slot {
                    source,
                    generation: 1,
                    current: key,
                    candidate: None,
                    last: None,
                    warning: None,
                    refused: 0,
                },
            );
        }
        Ok(Self {
            data: root,
            slots: Mutex::new(Slots {
                bots: slots,
                rotations: 0,
            }),
        })
    }

    pub(super) fn admit(&self, bot: &str, bearer: &str) -> Admission {
        let key = digest(bearer);
        let slots = self.slots.lock().unwrap();
        let Some(slot) = slots.bots.get(bot) else {
            return Admission::Refused;
        };
        if same(&key, &slot.current) {
            Admission::Current(slot.generation)
        } else if let Some(candidate) = slot.candidate.as_ref().filter(|c| same(&key, &c.key)) {
            Admission::Candidate(candidate.rotate)
        } else {
            Admission::Refused
        }
    }

    pub(super) fn generation(&self, bot: &str) -> u64 {
        self.slots
            .lock()
            .unwrap()
            .bots
            .get(bot)
            .map_or(0, |s| s.generation)
    }

    /// An event from a connection of an earlier generation: refused and counted.
    pub(super) fn late(&self, bot: &str) {
        if let Some(slot) = self.slots.lock().unwrap().bots.get_mut(bot) {
            slot.refused += 1;
        }
    }

    /// Stage the key in a data-directory file. It switches nothing until a connection using it
    /// proves it is the Bot; a later stage replaces an earlier one. A key current or staged for any
    /// Bot cannot be staged for another, checked under the one lock every stage takes.
    pub(super) fn stage(&self, bot: &str, file: &str) -> Result<Value> {
        let (parent, name) = split(file);
        let (directory, beside) = match &self
            .slots
            .lock()
            .unwrap()
            .bots
            .get(bot)
            .ok_or("QQ Bot not configured")?
            .source
        {
            Source::File(key) => (key.directory(&self.data)?, key.parent.as_deref() == parent),
            Source::Environment => {
                return Err("an environment QQ key changes only on restart".into());
            }
        };
        let identity = directory.identity()?;
        // A candidate beside the key file is read through the handle the switch will write through.
        let secret = if beside {
            read(&directory, name)?
        } else {
            read(&self.data, file)?
        };
        let key = digest(&secret);
        let mut slots = self.slots.lock().unwrap();
        if slots.bots.values().any(|s| same(&s.current, &key)) {
            return Err("a staged QQ key must differ from every current key".into());
        }
        if slots
            .bots
            .iter()
            .any(|(id, s)| id != bot && s.candidate.as_ref().is_some_and(|c| same(&c.key, &key)))
        {
            return Err("a staged QQ key must differ from every other Bot's staged key".into());
        }
        slots.rotations += 1;
        let rotate = slots.rotations;
        let slot = slots.bots.get_mut(bot).ok_or("QQ Bot not configured")?;
        slot.candidate = Some(Candidate {
            rotate,
            key,
            secret,
            directory,
            identity,
        });
        Ok(json!({"bot":bot,"generation":slot.generation,"staged":true}))
    }

    /// The connection admitted under this rotate proved it is the Bot: the key file takes the key
    /// and the Bot its next generation. The caller holds the lock outbound routing takes, so both
    /// change at one point.
    pub(super) fn promote(&self, bot: &str, rotate: u64) -> Result<u64> {
        let mut slots = self.slots.lock().unwrap();
        let slot = slots.bots.get_mut(bot).ok_or("QQ Bot not configured")?;
        let candidate = slot
            .candidate
            .take_if(|c| c.rotate == rotate)
            .ok_or("QQ key no longer staged")?;
        let Source::File(file) = &slot.source else {
            return Err("an environment QQ key changes only on restart".into());
        };
        // The switch writes through the directory the key was staged against, and only while the
        // data directory still names that directory.
        let now = file.directory(&self.data).and_then(|d| d.identity());
        if now.ok() != Some(candidate.identity) {
            slot.last = Some("key_directory_changed");
            return Err("QQ key directory changed since the key was staged".into());
        }
        #[cfg(test)]
        if let Some(hook) = BEFORE_RENAME.take() {
            hook();
        }
        let (durable, committed) = match file.replace(&candidate.directory, &candidate.secret) {
            Ok(written) => written,
            Err(error) => {
                slot.last = Some("key_file_unwritable");
                return Err(error);
            }
        };
        // The directory may be swapped between the check above and the rename. The Bot moves only
        // to the key the data directory names now.
        if self.data.file_identity(&file.path()).ok() != Some(committed) {
            slot.last = Some("key_directory_changed");
            return Err("QQ key directory changed during the switch".into());
        }
        slot.current = candidate.key;
        slot.generation += 1;
        slot.last = Some("switched");
        slot.warning = (!durable).then_some("key_directory_not_synced");
        Ok(slot.generation)
    }

    /// The connection admitted under this rotate did not prove it is the Bot: its stage is dropped
    /// and nothing else changes. A later stage, even of the same key, is not its to drop.
    pub(super) fn refuse(&self, bot: &str, rotate: u64, reason: &'static str) {
        if let Some(slot) = self.slots.lock().unwrap().bots.get_mut(bot)
            && slot.candidate.as_ref().is_some_and(|c| c.rotate == rotate)
        {
            slot.candidate = None;
            slot.last = Some(reason);
        }
    }

    pub(super) fn status(&self, bot: &str) -> Option<Value> {
        self.slots.lock().unwrap().bots.get(bot).map(|s| {
            json!({"generation":s.generation,"credential":match s.source {
                Source::Environment => "environment",
                Source::File(_) => "file",
            },"staged":s.candidate.is_some(),"last_switch":s.last,"durability_warning":s.warning,"late_events_refused":s.refused})
        })
    }
}

#[cfg(test)]
mod tests {
    //! Round 2: where a switch writes the key (B11), how long its temporary name is (B14), and what it
    //! reports when the directory sync after the rename fails (B10).
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    const FIRST: &str = "credentials-first-synthetic-key";
    const SECOND: &str = "credentials-second-synthetic-key";
    static NEXT: AtomicU64 = AtomicU64::new(0);

    struct Data(std::path::PathBuf);
    impl Drop for Data {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    /// A data directory whose key file holds the first key, with the second key staged beside it.
    fn data(file: &str) -> Data {
        let data = Data(std::env::temp_dir().join(format!(
            "yuki-qq-credentials-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::SeqCst)
        )));
        std::fs::create_dir_all(data.0.join("qq-keys")).unwrap();
        std::fs::write(data.0.join(file), format!("{FIRST}\n")).unwrap();
        std::fs::write(data.0.join("qq-keys/100.next"), format!("{SECOND}\n")).unwrap();
        data
    }

    fn load(data: &Data, file: &str) -> Credentials {
        Credentials::load(
            &data.0,
            &[Bot {
                self_id: "100".into(),
                stage: "stage".into(),
                token_env: None,
                token_file: Some(file.into()),
                typing_private: false,
            }],
        )
        .unwrap()
    }

    /// Stage the second key; the rotate number a candidate connection would be admitted under.
    fn rotate(credentials: &Credentials) -> u64 {
        credentials.stage("100", "qq-keys/100.next").unwrap();
        credentials.slots.lock().unwrap().rotations
    }

    fn visible(data: &Data, file: &str) -> String {
        std::fs::read_to_string(data.0.join(file))
            .unwrap()
            .trim()
            .to_owned()
    }

    /// The operator replaces the key directory with a new one holding the same files.
    fn replace_directory(data: &Data) {
        std::fs::rename(data.0.join("qq-keys"), data.0.join("qq-keys-replaced")).unwrap();
        std::fs::create_dir(data.0.join("qq-keys")).unwrap();
        std::fs::write(data.0.join("qq-keys/100.key"), format!("{FIRST}\n")).unwrap();
        std::fs::write(data.0.join("qq-keys/100.next"), format!("{SECOND}\n")).unwrap();
    }

    /// B14: the temporary file's name does not grow with the key file's, so a 231-byte name rotates.
    #[test]
    fn a_key_file_with_a_231_byte_name_rotates() {
        let file = format!("qq-keys/{}", "k".repeat(231));
        let data = data(&file);
        let credentials = load(&data, &file);
        let rotate = rotate(&credentials);
        assert_eq!(
            credentials.promote("100", rotate).ok(),
            Some(2),
            "a key file with a 231-byte name could not rotate"
        );
        assert_eq!(visible(&data, &file), SECOND);
    }

    /// B10: once the rename has happened the new key is the one on disk. A directory sync that fails
    /// after it still switches the Bot, and is reported as a durability warning.
    #[test]
    fn a_failed_directory_sync_after_the_rename_still_switches_to_the_key_on_disk() {
        let file = "qq-keys/100.key";
        let data = data(file);
        let credentials = load(&data, file);
        let rotate = rotate(&credentials);
        crate::media::blob::FAIL_DIRECTORY_SYNC.set(true);
        let promoted = credentials.promote("100", rotate);
        crate::media::blob::FAIL_DIRECTORY_SYNC.set(false);
        assert_eq!(visible(&data, file), SECOND, "the rename did not happen");
        assert_eq!(
            promoted.ok(),
            Some(2),
            "the key on disk switched while the Bot stayed on the old one"
        );
        let status = credentials.status("100").unwrap();
        assert_eq!(
            (
                &status["generation"],
                &status["last_switch"],
                &status["durability_warning"]
            ),
            (
                &json!(2),
                &json!("switched"),
                &json!("key_directory_not_synced")
            )
        );
        assert!(matches!(
            credentials.admit("100", SECOND),
            Admission::Current(2)
        ));
    }

    /// B11: a key directory replaced while the service runs. The switch writes the key file the data
    /// directory names now, not the one in the directory opened at startup.
    #[test]
    fn a_switch_writes_the_key_directory_the_data_directory_names_now() {
        let file = "qq-keys/100.key";
        let data = data(file);
        let credentials = load(&data, file);
        replace_directory(&data);
        let rotate = rotate(&credentials);
        assert_eq!(credentials.promote("100", rotate).ok(), Some(2));
        assert_eq!(
            visible(&data, file),
            SECOND,
            "the switch wrote the key directory opened at startup"
        );
        assert_eq!(visible(&data, "qq-keys-replaced/100.key"), FIRST);
    }

    /// B11: a key directory that changed hands after the candidate was read refuses the switch, and
    /// nothing moves.
    #[test]
    fn a_key_directory_replaced_after_the_stage_refuses_the_switch() {
        let file = "qq-keys/100.key";
        let data = data(file);
        let credentials = load(&data, file);
        let rotate = rotate(&credentials);
        replace_directory(&data);
        assert!(
            credentials.promote("100", rotate).is_err(),
            "a switch wrote a key directory that changed hands after the stage"
        );
        let status = credentials.status("100").unwrap();
        assert_eq!(
            (&status["generation"], &status["last_switch"]),
            (&json!(1), &json!("key_directory_changed"))
        );
        assert_eq!(visible(&data, file), FIRST);
        assert_eq!(visible(&data, "qq-keys-replaced/100.key"), FIRST);
    }

    /// r3 B10: the key directory swapped after the switch checked it and before its rename. The key
    /// the data directory names did not change, so the Bot keeps its generation and the old key.
    #[test]
    fn a_key_directory_swapped_before_the_rename_keeps_the_old_generation() {
        let file = "qq-keys/100.key";
        let data = std::sync::Arc::new(data(file));
        let credentials = load(&data, file);
        let rotate = rotate(&credentials);
        let swapped = data.clone();
        BEFORE_RENAME.set(Some(Box::new(move || replace_directory(&swapped))));
        let promoted = credentials.promote("100", rotate);
        BEFORE_RENAME.set(None);
        assert_eq!(
            visible(&data, file),
            FIRST,
            "the key the data directory names changed"
        );
        let status = credentials.status("100").unwrap();
        assert_eq!(
            (&status["generation"], &status["last_switch"]),
            (&json!(1), &json!("key_directory_changed")),
            "the Bot moved to a key the data directory does not name ({promoted:?})"
        );
        assert!(promoted.is_err());
        assert!(matches!(
            credentials.admit("100", FIRST),
            Admission::Current(1)
        ));
    }
}
