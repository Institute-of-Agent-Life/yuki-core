//! Messages Yuki took back. Upstream keeps the row and says so only in the receipt of the recall, by a
//! digest that has the message's number in it.
use super::Import;
use crate::Result;
use serde_json::json;
use sha2::{Digest, Sha256};
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, HashMap, HashSet};

const TABLE: &str = "social_operation_receipts";

/// The digest's text after the number.
fn tail(conversation: &str, target: &str, kind: &str) -> String {
    // `social.repository.payload_hash`: sorted keys, no spaces.
    format!(
        "}},\"source_conversation_id\":{},\"target\":{{\"id\":{},\"kind\":{}}}}}",
        json!(conversation),
        json!(target),
        json!(kind)
    )
}
fn digests(event: i64, tail: &str) -> [String; 2] {
    [event.to_string(), format!("\"{event}\"")].map(|number| {
        let mut digest = Sha256::new();
        digest.update("{\"action\":\"recall_own_message\",\"payload\":{\"event_id\":");
        digest.update(number);
        digest.update(tail);
        format!("{:x}", digest.finalize())
    })
}

/// What was taken back, or may have been.
pub(crate) struct TakenBack {
    pub events: HashSet<i64>,
    /// How many receipts name a message.
    named: usize,
    /// The receipts that fit no number there ever was: everything Yuki had sent there before is meant.
    unnamed: Vec<String>,
}

struct Receipt {
    id: String,
    /// To whom, and by which Bot: the kind, the id and the presence.
    place: (String, String, String),
    tail: String,
    digest: String,
    at: Option<i64>,
}

/// The numbers of the messages that were taken back, up to the highest number there ever was.
pub(crate) async fn taken_back(source: &mut SqliteConnection, last: i64) -> Result<TakenBack> {
    let mut back = TakenBack {
        events: HashSet::new(),
        named: 0,
        unnamed: Vec::new(),
    };
    let known: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='table' AND name=? AND upper(sql) LIKE 'CREATE TABLE %')",
    )
    .bind(TABLE)
    .fetch_one(&mut *source)
    .await?;
    if !known {
        return Ok(back);
    }
    type Raw = (
        String,
        String,
        String,
        String,
        String,
        String,
        Option<String>,
    );
    let raw: Vec<Raw> = sqlx::query_as(
        "SELECT id,coalesce(target_kind,''),coalesce(target_id,''),coalesce(presence_id,''),coalesce(source_conversation_id,''),coalesce(payload_hash,''),created_at||''
         FROM social_operation_receipts WHERE action='recall_own_message' AND status IN('succeeded','uncertain','executing') ORDER BY created_at",
    )
    .fetch_all(&mut *source)
    .await?;
    if raw.is_empty() {
        return Ok(back);
    }
    let receipts: Vec<_> = raw
        .into_iter()
        .map(
            |(id, kind, target, presence, conversation, digest, at)| Receipt {
                id,
                tail: tail(&conversation, &target, &kind),
                place: (kind, target, presence),
                digest,
                at: at.as_deref().and_then(super::milliseconds),
            },
        )
        .collect();
    // Each number is tried once for each conversation somebody took something back in, not for each receipt.
    let mut wanted = BTreeMap::<&str, HashSet<&str>>::new();
    for receipt in &receipts {
        wanted
            .entry(&receipt.tail)
            .or_default()
            .insert(&receipt.digest);
    }
    let mut named = HashMap::<(&str, String), i64>::new();
    for (tail, digests_of) in &wanted {
        let mut open = digests_of.len();
        for event in (1..=last).rev() {
            if open == 0 {
                break;
            }
            for digest in digests(event, tail) {
                if digests_of.contains(digest.as_str())
                    && named.insert((*tail, digest), event).is_none()
                {
                    open -= 1;
                }
            }
        }
    }
    let mut unproven = HashMap::<&(String, String, String), Vec<&Receipt>>::new();
    for receipt in &receipts {
        if let Some(event) = named.get(&(receipt.tail.as_str(), receipt.digest.clone())) {
            back.events.insert(*event);
            back.named += 1;
        } else {
            unproven.entry(&receipt.place).or_default().push(receipt);
            back.unnamed.push(receipt.id.clone());
        }
    }
    if unproven.is_empty() {
        return Ok(back);
    }
    let sent: Vec<(i64, Option<String>, String, String, String)> = sqlx::query_as(
        "SELECT e.id,e.observed_at||'',CASE WHEN c.kind='private' THEN 'person' ELSE 'space' END,
          coalesce(CASE WHEN c.kind='private' THEN c.person_id ELSE c.space_id END,''),coalesce(e.author_presence_id,'')
         FROM chat_events e JOIN canonical_conversations c ON c.id=e.canonical_conversation_id WHERE e.author_kind='yuki'",
    )
    .fetch_all(&mut *source)
    .await?;
    for (event, observed, kind, target, presence) in sent {
        let Some(receipts) = unproven.get(&(kind, target, presence)) else {
            continue;
        };
        let observed = observed.as_deref().and_then(super::milliseconds);
        if receipts
            .iter()
            .any(|receipt| receipt.at.is_none() || observed.is_none() || observed <= receipt.at)
        {
            back.events.insert(event);
        }
    }
    Ok(back)
}

impl Import {
    pub(super) async fn recalls(&mut self, last: i64) -> Result<()> {
        let back = taken_back(&mut self.source, last).await?;
        for _ in 0..back.named {
            self.count(TABLE, "its_message_stays_behind");
        }
        for receipt in back.unnamed {
            self.leave(
                TABLE,
                "names_no_message_so_what_was_sent_before_stays_behind",
                receipt,
            );
        }
        self.barred = back.events;
        Ok(())
    }
}
