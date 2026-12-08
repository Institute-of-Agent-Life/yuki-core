//! The one owner of each QQ Bot's connection key. A key read from the environment is fixed until
//! restart; a key file can switch while running, and only to a key whose connection proved it is
//! the Bot. Each switch moves the Bot to its next generation; a connection keeps the generation it
//! was admitted with, so its events stop counting once the Bot has moved on.
use super::Bot;
use crate::Result;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    io::Write,
    path::{Path, PathBuf},
    sync::Mutex,
};

pub(super) type Key = [u8; 32];

enum Source {
    Environment,
    File(PathBuf),
}

struct Candidate {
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
    Candidate(Key),
    Refused,
}

pub(super) struct Credentials {
    data: PathBuf,
    slots: Mutex<HashMap<String, Slot>>,
}

fn digest(secret: &str) -> Key {
    Sha256::digest(secret.as_bytes()).into()
}

fn same(a: &Key, b: &Key) -> bool {
    a.iter().zip(b).fold(0u8, |diff, (x, y)| diff | (x ^ y)) == 0
}

/// A key file inside the data directory, named relative to it.
fn inside(data: &Path, file: &str) -> Result<PathBuf> {
    let path = data.join(file).canonicalize()?;
    if Path::new(file).is_absolute() || !path.starts_with(data.canonicalize()?) {
        return Err("QQ key file must be in data directory".into());
    }
    Ok(path)
}

fn read(path: &Path) -> Result<String> {
    let raw = std::fs::read_to_string(path)?;
    let secret = raw.trim();
    if secret.is_empty() || secret.len() > 4096 || secret.chars().any(char::is_control) {
        return Err("invalid QQ key file".into());
    }
    Ok(secret.to_owned())
}

/// Replace the key file whole: a crash leaves the old key or the new one, never a mix.
fn replace(path: &Path, secret: &str) -> Result<()> {
    let name = path.file_name().ok_or("invalid QQ key file")?;
    let staging = path.with_file_name(format!(".{}.switch", name.to_string_lossy()));
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create(true).truncate(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let mut file = options.open(&staging)?;
    file.write_all(secret.as_bytes())?;
    file.write_all(b"\n")?;
    file.sync_all()?;
    drop(file);
    std::fs::rename(&staging, path)?;
    Ok(())
}

impl Credentials {
    pub(super) fn load(data: &Path, bots: &[Bot]) -> Result<Self> {
        let mut slots = HashMap::new();
        let mut keys = HashSet::new();
        for bot in bots {
            let (source, secret) = match (&bot.token_env, &bot.token_file) {
                (Some(name), None) => (
                    Source::Environment,
                    std::env::var(name).map_err(|_| "QQ token unavailable")?,
                ),
                (None, Some(file)) => {
                    let path = inside(data, file)?;
                    let secret = read(&path)?;
                    (Source::File(path), secret)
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
            data: data.to_owned(),
            slots: Mutex::new(slots),
        })
    }

    pub(super) fn admit(&self, bot: &str, bearer: &str) -> Admission {
        let key = digest(bearer);
        let slots = self.slots.lock().unwrap();
        let Some(slot) = slots.get(bot) else {
            return Admission::Refused;
        };
        if same(&key, &slot.current) {
            Admission::Current(slot.generation)
        } else if slot.candidate.as_ref().is_some_and(|c| same(&key, &c.key)) {
            Admission::Candidate(key)
        } else {
            Admission::Refused
        }
    }

    pub(super) fn generation(&self, bot: &str) -> u64 {
        self.slots
            .lock()
            .unwrap()
            .get(bot)
            .map_or(0, |s| s.generation)
    }

    /// An event from a connection of an earlier generation: refused and counted.
    pub(super) fn late(&self, bot: &str) {
        if let Some(slot) = self.slots.lock().unwrap().get_mut(bot) {
            slot.refused += 1;
        }
    }

    /// Stage the key in a data-directory file. It switches nothing until a connection using it
    /// proves it is the Bot; a later stage replaces an earlier one.
    pub(super) fn stage(&self, bot: &str, file: &str) -> Result<Value> {
        if !matches!(
            self.slots
                .lock()
                .unwrap()
                .get(bot)
                .ok_or("QQ Bot not configured")?
                .source,
            Source::File(_)
        ) {
            return Err("an environment QQ key changes only on restart".into());
        }
        let secret = read(&inside(&self.data, file)?)?;
        let key = digest(&secret);
        let mut slots = self.slots.lock().unwrap();
        if slots.values().any(|s| same(&s.current, &key)) {
            return Err("a staged QQ key must differ from every current key".into());
        }
        let slot = slots.get_mut(bot).ok_or("QQ Bot not configured")?;
        slot.candidate = Some(Candidate { key, secret });
        Ok(json!({"bot":bot,"generation":slot.generation,"staged":true}))
    }

    /// The staged key's connection proved it is the Bot: the key file takes the key and the Bot
    /// its next generation.
    pub(super) fn promote(&self, bot: &str, key: &Key) -> Result<u64> {
        let mut slots = self.slots.lock().unwrap();
        let slot = slots.get_mut(bot).ok_or("QQ Bot not configured")?;
        let candidate = slot
            .candidate
            .take_if(|c| same(&c.key, key))
            .ok_or("QQ key no longer staged")?;
        let Source::File(path) = &slot.source else {
            return Err("an environment QQ key changes only on restart".into());
        };
        if let Err(error) = replace(path, &candidate.secret) {
            slot.last = Some("key_file_unwritable");
            return Err(error);
        }
        slot.current = candidate.key;
        slot.generation += 1;
        slot.last = Some("switched");
        Ok(slot.generation)
    }

    /// The staged key's connection did not prove it is the Bot: the key is dropped and nothing
    /// else changes.
    pub(super) fn refuse(&self, bot: &str, key: &Key, reason: &'static str) {
        if let Some(slot) = self.slots.lock().unwrap().get_mut(bot)
            && slot.candidate.as_ref().is_some_and(|c| same(&c.key, key))
        {
            slot.candidate = None;
            slot.last = Some(reason);
        }
    }

    pub(super) fn status(&self, bot: &str) -> Option<Value> {
        self.slots.lock().unwrap().get(bot).map(|s| {
            json!({"generation":s.generation,"credential":match s.source {
                Source::Environment => "environment",
                Source::File(_) => "file",
            },"staged":s.candidate.is_some(),"last_switch":s.last,"late_events_refused":s.refused})
        })
    }
}
