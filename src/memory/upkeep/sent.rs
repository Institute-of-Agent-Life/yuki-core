//! What was really sent, for each purpose and without any text: it alone decides whether something may be sent again.
//! What some item holds is in no other item's request, neither to be asked about nor beside something else.
use crate::Result;
use serde_json::Value;
use sqlx::SqliteConnection;
use std::collections::HashMap;

/// Whether the item of a record `t` holds it: from the request that left until its answer is applied or thrown away for
/// good, and for good when nobody knows of an answer. Only a certain refusal frees it before. An answered item is still
/// to be applied while it is open in a run that may go on, or keeps a choice its run has not published.
pub(super) const HELD: &str = "(t.state IN('out','unknown') OR (t.state='answered' AND EXISTS(SELECT 1 FROM memory_upkeep_items h
  JOIN memory_upkeep_runs hr ON hr.id=h.run WHERE h.id=t.item AND (h.held IS NOT NULL OR (h.state='open' AND hr.state IN('planned','running','cancelled'))))))";

/// What a request of an item asks for. A person's two profiles are two questions: the private one reads the public one.
pub(super) fn purpose(kind: &str, audience: Option<&str>) -> String {
    match audience {
        Some(audience) if kind == "profile" => format!("{kind}:{audience}"),
        _ => kind.into(),
    }
}

/// By number, and whether it may still become free: nobody has heard the end of its request, or its answer waits.
type Held = HashMap<i64, bool>;
pub(super) struct Barred {
    /// Those whose text now is the text that was sent.
    facts: Held,
    events: Held,
    replies: Held,
}
impl Barred {
    pub(super) fn fact(&self, number: i64) -> bool {
        self.facts.contains_key(&number)
    }
    pub(super) fn event(&self, event: i64) -> bool {
        self.events.contains_key(&event)
    }
    pub(super) fn reply(&self, reply: i64) -> bool {
        self.replies.contains_key(&reply)
    }
    /// A mark of what has been read stops before these: whether they were is not known yet.
    pub(super) fn fact_waits(&self, number: i64) -> bool {
        self.facts.get(&number) == Some(&true)
    }
    pub(super) fn event_waits(&self, event: i64) -> bool {
        self.events.get(&event) == Some(&true)
    }
}
/// What a new request of this purpose may not hold now.
pub(super) async fn barred(db: &mut SqliteConnection, purpose: &str) -> Result<Barred> {
    let rows: Vec<(String, i64, bool)> = sqlx::query_as(&format!(
        "SELECT t.what,t.number,min(t.state<>'unknown') FROM memory_upkeep_sent t LEFT JOIN memory_facts f ON t.what='fact' AND f.number=t.number
         WHERE t.purpose=? AND {HELD} AND (t.what<>'fact' OR f.revision=t.version) GROUP BY t.what,t.number"
    ))
    .bind(purpose)
    .fetch_all(db)
    .await?;
    let of = |what: &str| {
        rows.iter()
            .filter(|r| r.0 == what)
            .map(|r| (r.1, r.2))
            .collect()
    };
    Ok(Barred {
        facts: of("fact"),
        events: of("event"),
        replies: of("reply"),
    })
}
/// Whether another item, of any run, holds something of this request.
pub(super) async fn elsewhere(
    db: &mut SqliteConnection,
    item: &str,
    purpose: &str,
    sent: &Value,
) -> Result<bool> {
    Ok(sqlx::query_scalar(&format!(
        "SELECT EXISTS(SELECT 1 FROM memory_upkeep_sent t JOIN json_each(?3) s ON t.what=json_extract(s.value,'$[0]')
          AND t.number=json_extract(s.value,'$[1]') AND t.version=json_extract(s.value,'$[2]')
          WHERE t.purpose=?2 AND t.item<>?1 AND {HELD})"
    ))
    .bind(item)
    .bind(purpose)
    .bind(sent.to_string())
    .fetch_one(db)
    .await?)
}
/// Record what a request holds, in the transaction that lets it leave. Nothing leaves that another item holds, however
/// long ago this one was prepared.
pub(super) async fn out(
    db: &mut SqliteConnection,
    item: &str,
    purpose: &str,
    sent: &Value,
) -> Result<()> {
    if elsewhere(db, item, purpose, sent).await? {
        return Err("upkeep material is held by another request".into());
    }
    sqlx::query("INSERT INTO memory_upkeep_sent(item,purpose,what,number,version,state)
        SELECT DISTINCT ?1,?2,json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]'),'out' FROM json_each(?3) WHERE true
        ON CONFLICT(item,what,number,version) DO UPDATE SET state='out'")
        .bind(item).bind(purpose).bind(sent.to_string()).execute(db).await?;
    Ok(())
}
/// Whether an item still has a request out.
pub(super) async fn waits(db: &mut SqliteConnection, item: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM memory_upkeep_sent WHERE item=? AND state='out')",
    )
    .bind(item)
    .fetch_one(db)
    .await?)
}
/// What became of the request an item had out. Whether it had one.
pub(super) async fn became(db: &mut SqliteConnection, item: &str, state: &str) -> Result<bool> {
    let known = sqlx::query("UPDATE memory_upkeep_sent SET state=? WHERE item=? AND state='out'")
        .bind(state)
        .bind(item)
        .execute(db)
        .await?;
    Ok(known.rows_affected() > 0)
}
