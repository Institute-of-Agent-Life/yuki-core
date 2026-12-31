//! What a connection sends before the account it is signed in to is proven. It counts only once the answer is
//! right. When no right answer comes, only where something was said is kept, never what: the next connection
//! that proves its account asks the platform for it.
use super::frame;
use axum::extract::ws::{Message, Utf8Bytes};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, HashMap},
    sync::Mutex,
};

/// A handshake lasts a few seconds. More than this in it ends the handshake.
const MOST: usize = 1024;
const MOST_BYTES: usize = 16 * 1024 * 1024;
/// How far back a missed message may have been said.
const OLDEST: i64 = 3600;
const PLACES: usize = 256;

pub(super) struct Early {
    pub(super) messages: Vec<Message>,
    bytes: usize,
    kept: bool,
    pub(super) full: bool,
}

impl Early {
    pub(super) fn new() -> Self {
        Self {
            messages: Vec::new(),
            bytes: 0,
            kept: true,
            full: false,
        }
    }
    /// For a Bot that another connection still serves, which hears the same.
    pub(super) fn unkept() -> Self {
        Self {
            kept: false,
            ..Self::new()
        }
    }
    /// Whether there was room for it.
    pub(super) fn keep(&mut self, raw: Utf8Bytes) -> bool {
        if !self.kept {
            return true;
        }
        self.bytes += raw.len();
        self.messages.push(Message::Text(raw));
        self.full = self.messages.len() > MOST || self.bytes > MOST_BYTES;
        !self.full
    }
}

/// A conversation: whether it is a group, and its number.
pub(super) type Place = (bool, i64);
#[derive(Clone)]
pub(super) struct Gap {
    /// In seconds.
    pub(super) since: i64,
    /// How many messages of each were not taken.
    pub(super) places: BTreeMap<Place, usize>,
}

/// What each Bot has still to ask for.
#[derive(Default)]
pub(super) struct Missed(Mutex<HashMap<String, Gap>>);

impl Missed {
    pub(super) fn note(&self, bot: &str, messages: &[Message], now: i64) {
        let mut count = 0;
        let mut all = self.0.lock().unwrap();
        for message in messages {
            let Message::Text(raw) = message else {
                continue;
            };
            let Ok(packet) = serde_json::from_str::<Value>(raw) else {
                continue;
            };
            let group = packet["message_type"] == "group";
            let number = frame::user(&packet[if group { "group_id" } else { "user_id" }])
                .and_then(|number| number.parse::<i64>().ok());
            let (Some(number), true) = (number, packet["post_type"] == "message") else {
                continue;
            };
            let gap = all.entry(bot.to_owned()).or_insert_with(|| Gap {
                since: now,
                places: BTreeMap::new(),
            });
            let at = packet["time"].as_i64().unwrap_or(now);
            gap.since = gap.since.min(at.max(now - OLDEST));
            if gap.places.len() < PLACES || gap.places.contains_key(&(group, number)) {
                *gap.places.entry((group, number)).or_default() += 1;
                count += 1;
            }
        }
        if !messages.is_empty() {
            eprintln!(
                "{}",
                json!({"notice":"QQ connection ended before its messages counted","messages":messages.len(),
                    "fetched_by_the_next_connection":count})
            );
        }
    }
    pub(super) fn of(&self, bot: &str) -> Option<Gap> {
        self.0.lock().unwrap().get(bot).cloned()
    }
    pub(super) fn fetched(&self, bot: &str, place: Place) {
        let mut all = self.0.lock().unwrap();
        if let Some(gap) = all.get_mut(bot) {
            gap.places.remove(&place);
            if gap.places.is_empty() {
                all.remove(bot);
            }
        }
    }
}
