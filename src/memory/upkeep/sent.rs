//! What was really sent, for each purpose and without any text: it alone decides whether something may be sent again.
//! What is still out, or came to an end nobody knows, never is, neither to be asked about nor beside something else.
//! Only a certain refusal frees it. What was answered follows the marks of what has been read.
use crate::Result;
use serde_json::Value;
use sqlx::SqliteConnection;
use std::collections::HashSet;

pub(super) struct Barred {
    /// By number, those whose text now is the text that was sent.
    facts: HashSet<i64>,
    events: HashSet<i64>,
    replies: HashSet<i64>,
}
impl Barred {
    pub(super) fn fact(&self, number: i64) -> bool {
        self.facts.contains(&number)
    }
    pub(super) fn event(&self, event: i64) -> bool {
        self.events.contains(&event)
    }
    pub(super) fn reply(&self, reply: i64) -> bool {
        self.replies.contains(&reply)
    }
}
/// What a request of this purpose may not hold now.
pub(super) async fn barred(db: &mut SqliteConnection, purpose: &str) -> Result<Barred> {
    let rows: Vec<(String, i64)> = sqlx::query_as(
        "SELECT t.what,t.number FROM memory_upkeep_sent t LEFT JOIN memory_facts f ON t.what='fact' AND f.number=t.number
         WHERE t.purpose=? AND t.state IN('out','unknown') AND (t.what<>'fact' OR f.revision=t.version)",
    )
    .bind(purpose)
    .fetch_all(db)
    .await?;
    let of = |what: &str| rows.iter().filter(|r| r.0 == what).map(|r| r.1).collect();
    Ok(Barred {
        facts: of("fact"),
        events: of("event"),
        replies: of("reply"),
    })
}
/// Record what a request holds, in the transaction that lets it leave.
pub(super) async fn out(
    db: &mut SqliteConnection,
    item: &str,
    purpose: &str,
    sent: &Value,
) -> Result<()> {
    sqlx::query("INSERT INTO memory_upkeep_sent(item,purpose,what,number,version,state)
        SELECT DISTINCT ?1,?2,json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]'),'out' FROM json_each(?3) WHERE true
        ON CONFLICT(item,what,number,version) DO UPDATE SET state='out'")
        .bind(item).bind(purpose).bind(sent.to_string()).execute(db).await?;
    Ok(())
}
/// What became of the request an item had out.
pub(super) async fn became(db: &mut SqliteConnection, item: &str, state: &str) -> Result<()> {
    sqlx::query("UPDATE memory_upkeep_sent SET state=? WHERE item=? AND state='out'")
        .bind(state)
        .bind(item)
        .execute(db)
        .await?;
    Ok(())
}
