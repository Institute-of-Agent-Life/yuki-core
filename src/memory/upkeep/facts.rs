//! What a consolidation compares: each active fact with its partition and its signature.
use crate::{Result, memory::scope};
use serde_json::json;
use sqlx::{Row, SqliteConnection};
use std::collections::{HashMap, HashSet};

#[derive(Clone)]
pub(super) struct Fact {
    pub id: String,
    pub number: i64,
    pub kind: String,
    pub person: Option<String>,
    pub space: Option<String>,
    pub visibility: String,
    pub key: String,
    pub revision: i64,
    pub contested: bool,
    pub body: String,
    pub confidence: Option<f64>,
    pub category: Option<String>,
    pub sort: String,
    pub importance: i64,
    pub from: Option<String>,
    pub until: Option<String>,
    pub title: Option<String>,
    /// A person asked for it, or corrected it with their own hand since, in chat or in the client: it is theirs.
    pub explicit: bool,
    /// On a list an owner wrote by hand. Not part of the signature: a pin set while a call is out is read when it
    /// is applied.
    pub pinned: bool,
    pub authority: String,
    /// Whether anything is recorded of where it was said. What has no such record is compared with nothing.
    pub heard: bool,
    /// Facts are only ever compared inside one partition: the same person as written, the same place, kind and
    /// readers, and evidence from the same conversations and speakers. A private memory never meets a group's, one
    /// group's never another's, and a merge of two people joins neither one's.
    pub partition: String,
    pub signature: String,
}
impl Fact {
    /// Whether a person settled it: no model call rewrites or replaces it.
    pub(super) fn held(&self) -> bool {
        self.explicit || self.pinned
    }
    /// Whether a distillation may only read it.
    pub(super) fn fixed(&self) -> bool {
        self.held()
            || self.contested
            || self.authority == "third_party"
            || self.visibility == "global"
    }
}

/// Whether a fact `f` rests on something that may not be read now: a closed conversation, somebody's private chat under an
/// account that is no longer theirs, or a message that may not be (`material::STANDS`).
fn unreadable() -> String {
    format!(
        "EXISTS(SELECT 1 FROM memory_evidence w JOIN entries wn ON wn.id=w.entry LEFT JOIN assignments ws ON ws.id=wn.actor_stage WHERE w.fact=f.id
          AND (wn.closed_at IS NOT NULL OR ws.status<>'active' OR EXISTS(SELECT 1 FROM events e JOIN entries n ON n.id=e.entry_id
           LEFT JOIN assignments s ON s.id=e.actor_stage LEFT JOIN persons p ON p.id=e.raw_actor LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id)
           WHERE e.id=w.event AND NOT coalesce(({}),1))))",
        super::material::STANDS
    )
}
/// Those of these facts for which that is so.
pub(super) async fn gone(db: &mut SqliteConnection, numbers: &[i64]) -> Result<HashSet<i64>> {
    Ok(sqlx::query_scalar(&format!(
        "SELECT f.number FROM memory_facts f WHERE f.number IN(SELECT value FROM json_each(?)) AND {}",
        unreadable()
    ))
    .bind(serde_json::to_string(numbers)?)
    .fetch_all(db)
    .await?
    .into_iter()
    .collect())
}

/// The facts of these numbers that a Dream may read now, or every one. An unread episode is left to its distillation.
pub(super) async fn load(
    db: &mut SqliteConnection,
    numbers: Option<&[i64]>,
) -> Result<HashMap<i64, Fact>> {
    read(db, numbers, true).await
}
/// The same for every active fact, whether or not a Dream may read it now: a signature does not depend on that.
pub(super) async fn all(db: &mut SqliteConnection, numbers: &[i64]) -> Result<HashMap<i64, Fact>> {
    read(db, Some(numbers), false).await
}
async fn read(
    db: &mut SqliteConnection,
    numbers: Option<&[i64]>,
    readable: bool,
) -> Result<HashMap<i64, Fact>> {
    let mine = crate::settings::get().reflection.self_memory;
    let rows = sqlx::query(&format!(
        "SELECT f.id,f.number,f.kind,f.person,f.space,f.visibility,f.fact_key,f.revision,s.conflict_state,
          v.body,v.confidence,d.category,coalesce(d.kind,'fact') AS sort,coalesce(d.importance,3) AS importance,d.valid_from,d.valid_until,f.title,
          coalesce(a.authority,'') AS authority,
          coalesce(a.authority='explicit',0) OR f.created_execution IN(SELECT execution FROM memory_command_events)
           OR EXISTS(SELECT 1 FROM memory_versions h LEFT JOIN executions hx ON hx.id=h.execution LEFT JOIN events he ON he.id=hx.source
            WHERE h.fact=f.id AND (h.execution IN(SELECT execution FROM memory_command_events) OR json_extract(he.envelope,'$.kind')='personal_action')) AS explicit,
          EXISTS(SELECT 1 FROM memory_resident_sets o JOIN json_each(o.fact_numbers) pin ON pin.value=f.number WHERE o.source='owner') AS pinned,
          f.visibility_entry AS place,
          (SELECT group_concat(id) FROM (SELECT id FROM memory_evidence WHERE fact=f.id AND quote IS NOT NULL ORDER BY id)) AS proofs,
          (SELECT group_concat(line) FROM (SELECT DISTINCT json_array(n.scope,CASE n.scope WHEN 'private' THEN n.actor_stage ELSE n.space END,
             CASE WHEN f.person IS NOT NULL THEN e.author END) AS line FROM memory_evidence e JOIN entries n ON n.id=e.entry WHERE e.fact=f.id ORDER BY line)) AS heard
         FROM memory_facts f JOIN memory_fact_states s ON s.id=f.id JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
         LEFT JOIN extract_fact_details d ON d.fact=f.id LEFT JOIN memory_attributions a ON a.fact=f.id
         LEFT JOIN persons p ON p.id=f.person LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         LEFT JOIN entries place ON place.id=f.visibility_entry LEFT JOIN assignments ps ON ps.id=place.actor_stage
         LEFT JOIN persons peer ON peer.id=ps.original_person LEFT JOIN persons host ON host.id=coalesce(peer.current_root,peer.id)
         WHERE f.status='active' AND v.body IS NOT NULL AND (?1 IS NULL OR f.number IN(SELECT value FROM json_each(?1)))
          AND (NOT ?3 OR (NOT {} AND (?2 OR f.kind<>'self') AND (f.person IS NULL OR (p.enabled AND r.enabled)) AND (peer.id IS NULL OR (peer.enabled AND host.enabled))
           AND (d.valid_until IS NULL OR julianday(d.valid_until)>julianday('now'))
           AND f.id NOT IN(SELECT fact FROM memory_distill_unread)))",
        unreadable()
    ))
    .bind(numbers.map(serde_json::to_string).transpose()?)
    .bind(mine)
    .bind(readable)
    .fetch_all(db)
    .await?;
    let mut found = HashMap::new();
    for row in rows {
        let heard: Option<String> = row.try_get("heard")?;
        let fact = Fact {
            id: row.try_get("id")?,
            number: row.try_get("number")?,
            kind: row.try_get("kind")?,
            person: row.try_get("person")?,
            space: row.try_get("space")?,
            visibility: row.try_get("visibility")?,
            key: row.try_get("fact_key")?,
            revision: row.try_get("revision")?,
            contested: row.try_get::<&str, _>("conflict_state")? == "contested",
            body: row.try_get("body")?,
            confidence: row.try_get("confidence")?,
            category: row.try_get("category")?,
            sort: row.try_get("sort")?,
            importance: row.try_get("importance")?,
            from: row.try_get("valid_from")?,
            until: row.try_get("valid_until")?,
            title: row.try_get("title")?,
            explicit: row.try_get("explicit")?,
            authority: row.try_get("authority")?,
            pinned: row.try_get("pinned")?,
            heard: heard.is_some(),
            partition: String::new(),
            signature: String::new(),
        };
        let proofs: Option<String> = row.try_get("proofs")?;
        let partition = scope::hash(&json!([
            fact.kind,
            fact.person,
            fact.space,
            fact.visibility,
            row.try_get::<Option<String>, _>("place")?,
            fact.sort,
            fact.authority == "third_party",
            heard
        ]));
        let signature = scope::hash(&json!([
            fact.revision,
            fact.contested,
            fact.key,
            fact.category,
            fact.importance,
            fact.from,
            fact.until,
            fact.title,
            fact.explicit,
            proofs,
            partition
        ]));
        found.insert(
            fact.number,
            Fact {
                partition,
                signature,
                ..fact
            },
        );
    }
    Ok(found)
}

/// Whether these facts may be read as far as Yuki's own memory goes: it is on, or none of them is Yuki's.
pub(super) async fn self_on(db: &mut SqliteConnection, numbers: &[i64]) -> Result<bool> {
    if crate::settings::get().reflection.self_memory {
        return Ok(true);
    }
    Ok(sqlx::query_scalar(
        "SELECT NOT EXISTS(SELECT 1 FROM memory_facts WHERE kind='self' AND number IN(SELECT value FROM json_each(?)))",
    )
    .bind(serde_json::to_string(numbers)?)
    .fetch_one(db)
    .await?)
}

/// These facts in the order given; None when one of them can no longer be read.
pub(super) async fn exactly(
    db: &mut SqliteConnection,
    numbers: &[i64],
) -> Result<Option<Vec<Fact>>> {
    let mut found = load(db, Some(numbers)).await?;
    Ok(numbers.iter().map(|n| found.remove(n)).collect())
}

pub(super) fn fingerprint(facts: &[Fact]) -> String {
    scope::hash(&json!(
        facts
            .iter()
            .map(|f| (f.number, &f.signature))
            .collect::<Vec<_>>()
    ))
}

pub(super) async fn checkpoint(db: &mut SqliteConnection, facts: &[&Fact]) -> Result<()> {
    for fact in facts {
        sqlx::query("INSERT INTO memory_upkeep_checkpoints(fact,signature) VALUES(?,?) ON CONFLICT(fact) DO UPDATE SET signature=excluded.signature")
            .bind(&fact.id).bind(&fact.signature).execute(&mut *db).await?;
    }
    Ok(())
}
