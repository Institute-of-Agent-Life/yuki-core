//! Item-by-item review of episode distillation, using the existing evidence,
//! visibility, conflict and memory-operation machinery. Input is untrusted.
use super::{
    evidence::{self, Source},
    facts::{self, Edit, Subject},
    metadata::{self, Patch},
    scope::{self, Reader},
};
use crate::Result;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

#[derive(clap::Args, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Review {
    execution: String,
    actor: String,
    /// Internal fact id. Supply an episode for distillation or a derived fact for retraction.
    number: i64,
    /// Distill one reviewed proposal. Omit only when inspecting an existing quality issue.
    #[arg(long)]
    proposal: Option<String>,
    /// Hash from an unchanged dry-run. Omission has no durable effects.
    #[arg(long)]
    apply: Option<String>,
}
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Proposal {
    subject: String,
    kind: String,
    content: String,
    importance: i64,
    evidence: Vec<String>,
    #[serde(default)]
    this_group_only: bool,
    updates: Option<i64>,
}

async fn readable(db: &mut SqliteConnection, r: &Reader, number: i64) -> Result<Value> {
    let id:String=sqlx::query_scalar("SELECT f.id FROM memory_facts f JOIN memory_fact_states s ON s.id=f.id WHERE f.number=? AND s.status='active' AND s.conflict_state='clear'")
        .bind(number).fetch_one(&mut *db).await?;
    let v = facts::read(db, r, Some(&id), "", 1, true, false).await?;
    Ok(v["items"][0].clone())
}

// Automatic facts only. A later hand edit, manual pin, public visibility or
// explicit attribution immediately invalidates the proposed quality operation.
async fn editable(db: &mut SqliteConnection, r: &Reader, fact: &Value) -> Result<()> {
    let id = fact["fact"].as_str().ok_or("missing fact")?;
    scope::writable(db, r, id).await?;
    let allowed:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM memory_facts f WHERE f.id=? AND f.visibility<>'global'
        AND (EXISTS(SELECT 1 FROM memory_distill_results d WHERE d.fact=f.id AND d.revision=f.revision)
        OR (f.revision=1 AND EXISTS(SELECT 1 FROM extraction_results x WHERE x.fact=f.id)))
        AND NOT EXISTS(SELECT 1 FROM memory_attributions a WHERE a.fact=f.id AND a.authority='explicit')
        AND NOT EXISTS(SELECT 1 FROM memory_command_events c WHERE c.execution=f.created_execution)
        AND NOT EXISTS(SELECT 1 FROM memory_resident_sets rs JOIN json_each(rs.fact_numbers) item ON item.value=f.number WHERE rs.source='owner'))")
        .bind(id).fetch_one(db).await?;
    if !allowed {
        return Err("manual, locked or public fact".into());
    }
    Ok(())
}

async fn distill(
    db: &mut SqliteConnection,
    r: &Reader,
    episode: &Value,
    proposal: Proposal,
) -> Result<Edit> {
    if episode["metadata"]["kind"] != "episode"
        || proposal.evidence.is_empty()
        || proposal.evidence.len() > 32
        || !matches!(proposal.kind.as_str(), "fact" | "preference")
        || !(1..=5).contains(&proposal.importance)
        || proposal.content.trim().is_empty()
        || proposal.content.chars().count() > 2048
    {
        return Err("invalid episode or proposal".into());
    }
    let rows=sqlx::query("SELECT e.id,e.entry_id,d.space,coalesce(p.current_root,p.id) AS person,v.quote,v.source_version,e.envelope
        FROM memory_evidence v JOIN events e ON e.id=v.event
        JOIN entries d ON d.id=e.entry_id AND d.closed_at IS NULL
        JOIN assignments a ON a.id=e.actor_stage AND a.kind='person' AND a.status='active' AND a.original_person=e.raw_actor
        JOIN assignments bot ON bot.id=e.bot_stage AND bot.status='active'
        JOIN persons p ON p.id=e.raw_actor AND p.enabled
        JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled
        WHERE v.fact=? AND v.kind='event' AND v.quote IS NOT NULL AND json_extract(e.envelope,'$.kind')='message'
        AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)
        ORDER BY e.id,v.id LIMIT 257")
        .bind(episode["fact"].as_str()).fetch_all(&mut *db).await?;
    if rows.is_empty() || rows.len() > 256 {
        return Err("missing or oversized original message set".into());
    }
    let mut sources = vec![];
    let mut speakers = vec![];
    let mut space = None;
    for (n, row) in rows.iter().enumerate() {
        let id: i64 = row.try_get("id")?;
        let entry: &str = row.try_get("entry_id")?;
        let author: &str = row.try_get("person")?;
        if !r.admits_entry(entry) || entry != r.base.home {
            return Err("outside the original conversation".into());
        }
        if !speakers.contains(&author) {
            speakers.push(author)
        }
        let alias = format!("event_{}", n + 1);
        if !proposal.evidence.contains(&alias) {
            continue;
        }
        let speaker = speakers
            .iter()
            .position(|a| *a == author)
            .ok_or("unknown speaker")?
            + 1;
        space = row.try_get::<Option<String>, _>("space")?;
        if proposal.subject != "group"
            && (proposal.subject != format!("person_{speaker}") || author != r.root)
        {
            return Err("speaker did not supply the evidence".into());
        }
        let quote: String = row.try_get("quote")?;
        let raw: Value = serde_json::from_str(row.try_get("envelope")?)?;
        let words: String = raw["segments"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|part| part["type"] == "text")
            .filter_map(|part| part["text"].as_str())
            .collect();
        let proof = evidence::event_proof(db, id, &quote).await?;
        if !words.contains(&quote) || proof.version != row.try_get::<String, _>("source_version")? {
            return Err("original evidence changed".into());
        }
        sources.push(Source::Event { id, quote });
    }
    if sources.len() != proposal.evidence.len() {
        return Err("unknown or repeated message alias".into());
    }
    let group = proposal.subject == "group";
    let local = group || proposal.this_group_only;
    if local && space.is_none() {
        return Err("group claim in a private episode".into());
    }
    let subject = Subject {
        kind: (if group {
            "group"
        } else if local {
            "person_group"
        } else {
            "person"
        })
        .into(),
        person: (!group).then(|| r.root.clone()),
        space: space.filter(|_| local),
        visibility: None,
        entry: None,
    };
    let content = metadata::normalize(&proposal.content);
    let fields = Patch {
        importance: Some(proposal.importance),
        kind: Some(proposal.kind.clone()),
        category: Some(proposal.kind.clone()),
        ..Default::default()
    };
    if let Some(number) = proposal.updates {
        let old = readable(db, r, number).await?;
        editable(db, r, &old).await?;
        if old["kind"] != subject.kind
            || old["person"] != json!(subject.person)
            || old["space"] != json!(subject.space)
        {
            return Err("update changed the target".into());
        }
        return Ok(Edit::Correct {
            fact: old["fact"].as_str().ok_or("fact")?.into(),
            revision: old["revision"].as_i64().ok_or("revision")?,
            proof: old["proof"].as_str().ok_or("proof")?.into(),
            body: content,
            confidence: Some(0.9),
            metadata: Some(fields),
            evidence: sources,
        });
    }
    Ok(Edit::Add {
        subject,
        fact_key: proposal.kind,
        body: content,
        confidence: Some(0.9),
        metadata: Some(fields),
        evidence: sources,
    })
}

pub(super) async fn apply(db: &mut SqliteConnection, q: &Review) -> Result<Value> {
    let reader = Reader::at(db, &q.execution, &q.actor, false, true).await?;
    let source = readable(db, &reader, q.number).await?;
    let id = source["fact"].as_str().ok_or("missing source")?;
    let revision = source["revision"].as_i64().ok_or("missing revision")?;
    let edit = if let Some(raw) = &q.proposal {
        if raw.len() > 32768 {
            return Err("distillation proposal too large".into());
        }
        distill(db, &reader, &source, serde_json::from_str(raw)?).await?
    } else {
        editable(db, &reader, &source).await?;
        Edit::Retract {
            fact: id.into(),
            revision,
            proof: source["proof"].as_str().ok_or("missing proof")?.into(),
        }
    };
    let review = scope::hash(&json!([q.execution, q.actor, reader.root, source, edit]));
    let action = match &edit {
        Edit::Add { .. } => "add",
        Edit::Correct { .. } => "correct",
        _ => "retract",
    };
    if let Some(saved) = &q.apply
        && *saved != review
    {
        return Err("stale review or different writer".into());
    }
    if let Edit::Add { subject, body, .. } = &edit {
        let duplicate:Option<String>=sqlx::query_scalar("SELECT f.id FROM memory_facts f JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
            JOIN json_each(?1) a ON a.value=f.id WHERE f.status='active' AND f.kind=?2 AND f.person IS ?3 AND f.space IS ?4
              AND f.id<>?5 AND trim(v.body)=?6 ORDER BY f.number LIMIT 1")
            .bind(serde_json::to_string(&scope::visible(db,&reader,None,"",i64::MAX).await?)?)
            .bind(&subject.kind).bind(&subject.person).bind(&subject.space).bind(id).bind(body).fetch_optional(&mut *db).await?;
        if let Some(fact) = duplicate {
            return Ok(json!({"action":"duplicate","fact":fact,"review":review,"applied":false}));
        }
    }
    if q.apply.is_none() {
        return Ok(
            json!({"action":action,"source_revision":revision,"review":review,"applied":false}),
        );
    }
    let key = format!("episode-review:{review}");
    let result = facts::edit(db, &reader, &q.execution, &q.actor, &key, &edit, false).await?;
    if q.proposal.is_some() {
        sqlx::query("INSERT INTO memory_distill_results VALUES(?,?,?,?,?)")
            .bind(&review)
            .bind(id)
            .bind(revision)
            .bind(result["fact"].as_str())
            .bind(result["revision"].as_i64())
            .execute(db)
            .await?;
    }
    Ok(json!({"action":action,"review":review,"applied":true,"result":result}))
}
