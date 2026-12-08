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

/// A key file named relative to the data directory, opened one component at a time below the
/// directory's own handle and never through a link.
struct KeyFile {
    directory: Root,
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
}

struct Slot {
    source: Source,
    generation: u64,
    current: Key,
    candidate: Option<Candidate>,
    last: Option<&'static str>,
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

fn digest(secret: &str) -> Key {
    Sha256::digest(secret.as_bytes()).into()
}

fn same(a: &Key, b: &Key) -> bool {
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

impl KeyFile {
    fn open(data: &Root, file: &str) -> Result<Self> {
        let (directory, name) = match file.rsplit_once('/') {
            Some((parent, name)) => (data.directory(parent), name),
            None => (data.try_clone(), file),
        };
        Ok(Self {
            directory: directory
                .map_err(|_| "QQ key file must be a regular file in the data directory")?,
            name: name.to_owned(),
        })
    }

    fn read(&self) -> Result<String> {
        read(&self.directory, &self.name)
    }

    /// Replace the key file whole: a crash leaves the old key or the new one, never a mix. The new
    /// key goes through a file this switch alone creates, private from its first byte, which is
    /// gone again whatever fails.
    fn replace(&self, secret: &str) -> Result<()> {
        let mut nonce = [0u8; 8];
        getrandom::fill(&mut nonce).map_err(|_| "QQ key switch nonce unavailable")?;
        let staging = format!(".{}.{:016x}.switch", self.name, u64::from_le_bytes(nonce));
        let file = self.directory.create(&staging)?;
        let written = self.write(file, &staging, secret);
        if written.is_err() {
            let _ = self.directory.unlink(&staging);
        }
        written
    }

    fn write(&self, mut file: std::fs::File, staging: &str, secret: &str) -> Result<()> {
        file.write_all(secret.as_bytes())?;
        file.write_all(b"\n")?;
        file.sync_all()?;
        drop(file);
        self.directory.replace(staging, &self.name)
    }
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
                    std::env::var(name).map_err(|_| "QQ token unavailable")?,
                ),
                (None, Some(file)) => {
                    let file = KeyFile::open(&root, file)?;
                    let secret = file.read()?;
                    (Source::File(file), secret)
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
        if !matches!(
            self.slots
                .lock()
                .unwrap()
                .bots
                .get(bot)
                .ok_or("QQ Bot not configured")?
                .source,
            Source::File(_)
        ) {
            return Err("an environment QQ key changes only on restart".into());
        }
        let secret = read(&self.data, file)?;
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
        if let Err(error) = file.replace(&candidate.secret) {
            slot.last = Some("key_file_unwritable");
            return Err(error);
        }
        slot.current = candidate.key;
        slot.generation += 1;
        slot.last = Some("switched");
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
            },"staged":s.candidate.is_some(),"last_switch":s.last,"late_events_refused":s.refused})
        })
    }
}
