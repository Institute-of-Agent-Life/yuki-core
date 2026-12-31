//! Messages Yuki took back. Upstream keeps the row and says so only in the receipt of the recall, by a
//! digest that has the message's number in it.
use super::{Import, Row};
use crate::Result;
use serde_json::json;
use sha2::{Digest, Sha256};
use sqlx::Row as _;
use std::collections::{BTreeMap, HashSet};

struct Recall {
    id: String,
    /// The digest's text up to the number, and after it.
    head: &'static str,
    tail: String,
    digest: String,
}
impl Recall {
    fn of(row: &Row) -> Self {
        // `social.repository.payload_hash`: sorted keys, no spaces.
        let tail = format!(
            "}},\"source_conversation_id\":{},\"target\":{{\"id\":{},\"kind\":{}}}}}",
            json!(row.string("source_conversation_id")),
            json!(row.string("target_id")),
            json!(row.string("target_kind"))
        );
        Self {
            id: row.string("id"),
            head: "{\"action\":\"recall_own_message\",\"payload\":{\"event_id\":",
            tail,
            digest: row.string("payload_hash"),
        }
    }
    fn names(&self, event: i64) -> bool {
        [event.to_string(), format!("\"{event}\"")]
            .iter()
            .any(|number| {
                let mut digest = Sha256::new();
                digest.update(self.head);
                digest.update(number);
                digest.update(&self.tail);
                format!("{:x}", digest.finalize()) == self.digest
            })
    }
}

impl Import {
    /// The numbers of the messages that were taken back, or may have been. When a receipt fits no number
    /// there ever was, everything Yuki had sent there before it is meant.
    pub(super) async fn recalled(&mut self, last: i64) -> Result<HashSet<i64>> {
        const TABLE: &str = "social_operation_receipts";
        let mut found = HashSet::new();
        let mut rows = BTreeMap::new();
        for row in self
            .rows(
                TABLE,
                "WHERE action='recall_own_message' AND status IN('succeeded','uncertain','executing') ORDER BY created_at",
            )
            .await?
        {
            rows.entry((row.string("target_kind"), row.string("target_id"), row.string("presence_id")))
                .or_insert_with(Vec::new)
                .push(row);
        }
        for ((kind, target, presence), rows) in rows {
            // Newest first: a message is taken back soon after it was sent.
            let sent = sqlx::query(
                "SELECT e.id,e.observed_at||'' FROM chat_events e JOIN canonical_conversations c ON c.id=e.canonical_conversation_id
                 WHERE e.author_kind='yuki' AND e.author_presence_id=?1
                 AND CASE WHEN c.kind='private' THEN ?2='person' AND c.person_id=?3 ELSE ?2='space' AND c.space_id=?3 END ORDER BY e.id DESC",
            )
            .bind(&presence)
            .bind(&kind)
            .bind(&target)
            .fetch_all(&mut self.source)
            .await?
            .iter()
            .map(|row| {
                let at: String = row.try_get(1)?;
                Ok((row.try_get::<i64, _>(0)?, super::milliseconds(&at)))
            })
            .collect::<Result<Vec<_>>>()?;
            for row in rows {
                let recall = Recall::of(&row);
                let named = sent
                    .iter()
                    .map(|(event, _)| *event)
                    .find(|event| recall.names(*event))
                    // Perhaps in a conversation that has changed hands, or gone from this database.
                    .or_else(|| (1..=last).rev().find(|event| recall.names(*event)));
                if let Some(event) = named {
                    found.insert(event);
                    self.count(TABLE, "its_message_stays_behind");
                    continue;
                }
                let at = row.time("created_at");
                found.extend(
                    sent.iter()
                        .filter(|(_, sent)| at.is_none() || sent.is_none() || *sent <= at)
                        .map(|(event, _)| *event),
                );
                self.leave(
                    TABLE,
                    "names_no_message_so_what_was_sent_before_stays_behind",
                    recall.id,
                );
            }
        }
        Ok(found)
    }
}
