//! What a connection sends before the account it is signed in to is proven. It counts only once the answer is
//! right. When no right answer comes, only which messages came is kept, never what they say, and only in this
//! process: a connection that proves its account asks the platform for them.
use super::frame;
use axum::extract::ws::{Message, Utf8Bytes};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, HashMap},
    sync::Mutex,
};
use tokio::sync::watch;

/// A handshake lasts a few seconds. More than this in it ends the handshake.
const MOST: usize = 1024;
const MOST_BYTES: usize = 16 * 1024 * 1024;
/// The missed messages of one Bot that are kept. More are only counted.
const MOST_MISSED: usize = 8192;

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
pub(super) struct Said {
    /// In seconds.
    pub(super) at: i64,
    pub(super) sender: String,
    /// The order they came in.
    pub(super) order: u64,
}
/// The messages of one conversation that nobody took, by the platform's ID.
pub(super) type Gap = BTreeMap<String, Said>;

/// What each Bot has still to ask for. A message leaves it only when the platform gave that very message again, so
/// one that is missed meanwhile stays.
pub(super) struct Missed {
    bots: Mutex<HashMap<String, BTreeMap<Place, Gap>>>,
    noted: watch::Sender<u64>,
}

impl Default for Missed {
    fn default() -> Self {
        Self {
            bots: Mutex::default(),
            noted: watch::Sender::new(0),
        }
    }
}

impl Missed {
    pub(super) fn note(&self, bot: &str, messages: &[Message], now: i64) {
        let (mut kept, mut lost) = (0, 0);
        {
            let mut bots = self.bots.lock().unwrap();
            let gaps = bots.entry(bot.to_owned()).or_default();
            let mut held: usize = gaps.values().map(BTreeMap::len).sum();
            let first = *self.noted.borrow() << 16;
            for (order, message) in (first..).zip(messages) {
                let Message::Text(raw) = message else {
                    continue;
                };
                let Ok(packet) = serde_json::from_str::<Value>(raw) else {
                    continue;
                };
                if packet["post_type"] != "message" {
                    continue;
                }
                let group = packet["message_type"] == "group";
                let place = frame::user(&packet[if group { "group_id" } else { "user_id" }])
                    .and_then(|number| number.parse::<i64>().ok());
                let (Some(number), Some(sender), Some(id), true) = (
                    place,
                    frame::user(&packet["user_id"]),
                    frame::id(&packet["message_id"]),
                    held < MOST_MISSED,
                ) else {
                    lost += 1;
                    continue;
                };
                let said = Said {
                    at: packet["time"].as_i64().unwrap_or(now),
                    sender,
                    order,
                };
                let gap = gaps.entry((group, number)).or_default();
                if gap.insert(id, said).is_none() {
                    held += 1;
                }
                kept += 1;
            }
            if gaps.is_empty() {
                bots.remove(bot);
            }
        }
        if !messages.is_empty() {
            eprintln!(
                "{}",
                json!({"notice":"QQ connection ended before its messages counted","messages":messages.len(),
                    "to_be_fetched":kept,"lost":lost})
            );
        }
        if kept > 0 {
            self.noted.send_modify(|times| *times += 1);
        }
    }
    /// Changes each time something is missed.
    pub(super) fn watch(&self) -> watch::Receiver<u64> {
        self.noted.subscribe()
    }
    pub(super) fn of(&self, bot: &str) -> Vec<(Place, Gap)> {
        let bots = self.bots.lock().unwrap();
        let gaps = bots.get(bot).into_iter().flatten();
        gaps.map(|(place, gap)| (*place, gap.clone())).collect()
    }
    /// The platform gave this message again, and it was taken or is not to be.
    pub(super) fn seen(&self, bot: &str, place: Place, id: &str) {
        let mut bots = self.bots.lock().unwrap();
        let Some(gaps) = bots.get_mut(bot) else {
            return;
        };
        if let Some(gap) = gaps.get_mut(&place) {
            gap.remove(id);
            if gap.is_empty() {
                gaps.remove(&place);
            }
        }
        if gaps.is_empty() {
            bots.remove(bot);
        }
    }
    /// When this sender said the first thing that is still missed, in seconds.
    pub(super) fn first(&self, bot: &str, sender: &str) -> Option<i64> {
        let bots = self.bots.lock().unwrap();
        let said = bots.get(bot)?.values().flat_map(BTreeMap::values);
        said.filter(|s| s.sender == sender).map(|s| s.at).min()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn said(id: i64, group: Option<i64>, time: i64) -> Message {
        let mut packet = json!({"post_type":"message","message_type":"private","user_id":200,"message_id":id,"time":time});
        if let Some(group) = group {
            packet["message_type"] = json!("group");
            packet["group_id"] = json!(group);
        }
        Message::Text(packet.to_string().into())
    }

    #[test]
    fn a_missed_message_is_open_until_it_is_seen_itself() {
        let missed = Missed::default();
        let mut watch = missed.watch();
        let heartbeat = Message::Text(json!({"post_type":"meta_event"}).to_string().into());
        missed.note("100", &[heartbeat], 50);
        assert!(!watch.has_changed().unwrap() && missed.of("100").is_empty());
        missed.note(
            "100",
            &[said(1, None, 10), said(2, None, 20), said(1, Some(700), 30)],
            50,
        );
        assert!(watch.has_changed().unwrap());
        watch.borrow_and_update();
        let asked = missed.of("100");
        // The same ID in another conversation is another message, and one that came meanwhile is a new one.
        missed.note("100", &[said(3, None, 5)], 50);
        assert!(watch.has_changed().unwrap());
        for (place, gap) in asked {
            for id in gap.keys().filter(|id| *id != "2") {
                missed.seen("100", place, id);
            }
        }
        let left = missed.of("100");
        assert_eq!(left.len(), 1);
        assert_eq!(
            (
                left[0].0,
                left[0].1.keys().map(String::as_str).collect::<Vec<_>>()
            ),
            ((false, 200), vec!["2", "3"])
        );
        assert_eq!(
            (missed.first("100", "200"), missed.first("100", "201")),
            (Some(5), None)
        );
        assert!(left[0].1["2"].order < left[0].1["3"].order);
    }
}
