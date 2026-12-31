//! What a consolidation compares: each active fact with its partition and its signature.
use crate::{Result, memory::scope};
use serde_json::json;
use sqlx::{Row, SqliteConnection};
use std::collections::HashMap;

#[derive(Clone)]
pub(super) struct Fact {
    pub id: String,
    pub number: i64,
    pub kind: String,
    pub person: Option<String>,
    pub root: Option<String>,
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
    pub explicit: bool,
    pub authority: String,
    pub created: String,
    /// Facts are only ever compared inside one partition: the same subject, place, audience and kind, and the
    /// same private chats behind them, so a private memory never meets a group's.
    pub partition: String,
    pub signature: String,
}

/// The facts of these numbers that a Dream may read now, or every one. An unread episode is left to its distillation.
pub(super) async fn load(
    db: &mut SqliteConnection,
    numbers: Option<&[i64]>,
) -> Result<HashMap<i64, Fact>> {
    let mine = crate::settings::get().reflection.self_memory;
    let rows = sqlx::query(
        "SELECT f.id,f.number,f.kind,f.person,coalesce(p.current_root,p.id) AS root,f.space,f.visibility,f.fact_key,f.revision,s.conflict_state,
          v.body,v.confidence,d.category,coalesce(d.kind,'fact') AS sort,coalesce(d.importance,3) AS importance,d.valid_from,d.valid_until,f.title,
          coalesce(a.authority,'') AS authority,
          coalesce(a.authority='explicit',0) OR f.created_execution IN(SELECT execution FROM memory_command_events) AS explicit,
          strftime('%Y-%m-%dT%H:%M:%SZ',(SELECT created_at FROM memory_versions WHERE fact=f.id AND revision=1)) AS created,
          coalesce(peer.current_root,peer.id) AS peer,place.space AS place,
          (SELECT group_concat(id) FROM (SELECT id FROM memory_evidence WHERE fact=f.id AND quote IS NOT NULL ORDER BY id)) AS proofs,
          (SELECT group_concat(root) FROM (SELECT DISTINCT coalesce(q.current_root,q.id) AS root FROM memory_evidence e
             JOIN entries n ON n.id=e.entry AND n.scope='private' JOIN assignments t ON t.id=n.actor_stage
             JOIN persons q ON q.id=t.original_person WHERE e.fact=f.id ORDER BY root)) AS chats
         FROM memory_facts f JOIN memory_fact_states s ON s.id=f.id JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
         LEFT JOIN extract_fact_details d ON d.fact=f.id LEFT JOIN memory_attributions a ON a.fact=f.id
         LEFT JOIN persons p ON p.id=f.person LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         LEFT JOIN entries place ON place.id=f.visibility_entry LEFT JOIN assignments ps ON ps.id=place.actor_stage
         LEFT JOIN persons peer ON peer.id=ps.original_person LEFT JOIN persons host ON host.id=coalesce(peer.current_root,peer.id)
         WHERE f.status='active' AND v.body IS NOT NULL AND (?1 IS NULL OR f.number IN(SELECT value FROM json_each(?1)))
          AND (?2 OR f.kind<>'self') AND (f.person IS NULL OR (p.enabled AND r.enabled)) AND (peer.id IS NULL OR (peer.enabled AND host.enabled))
          AND (d.valid_until IS NULL OR julianday(d.valid_until)>julianday('now'))
          AND f.id NOT IN(SELECT fact FROM memory_distill_unread)",
    )
    .bind(numbers.map(serde_json::to_string).transpose()?)
    .bind(mine)
    .fetch_all(db)
    .await?;
    let mut found = HashMap::new();
    for row in rows {
        let fact = Fact {
            id: row.try_get("id")?,
            number: row.try_get("number")?,
            kind: row.try_get("kind")?,
            person: row.try_get("person")?,
            root: row.try_get("root")?,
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
            created: row
                .try_get::<Option<String>, _>("created")?
                .unwrap_or_default(),
            partition: String::new(),
            signature: String::new(),
        };
        let chats: Option<String> = row.try_get("chats")?;
        let proofs: Option<String> = row.try_get("proofs")?;
        let partition = scope::hash(&json!([
            fact.kind,
            fact.root,
            fact.space,
            fact.visibility,
            row.try_get::<Option<String>, _>("peer")?,
            row.try_get::<Option<String>, _>("place")?,
            fact.sort,
            fact.authority == "third_party",
            chats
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

pub(super) async fn checkpoint(
    db: &mut SqliteConnection,
    facts: impl IntoIterator<Item = &Fact>,
) -> Result<()> {
    for fact in facts {
        sqlx::query("INSERT INTO memory_upkeep_checkpoints(fact,signature) VALUES(?,?) ON CONFLICT(fact) DO UPDATE SET signature=excluded.signature")
            .bind(&fact.id).bind(&fact.signature).execute(&mut *db).await?;
    }
    Ok(())
}
