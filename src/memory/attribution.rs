//! Explicit group attribution is derived from the original admitted QQ event.
//! An author may version their own group-scoped claim, never write as its new subject.
use super::{
    evidence, facts, metadata,
    scope::{self, Reader},
    tools,
};
use crate::{Result, ingress::reply::group_human_reply};
use serde_json::{Value, json};
use sqlx::SqliteConnection;

/// Whom a group claim is about, proved from the original group event.
#[derive(Clone, Debug)]
pub(super) enum Reference {
    /// The group itself: a group report.
    Group,
    /// The current speaker.
    Speaker,
    /// A person mentioned in, or replied to by, the original event.
    Member(String),
}
/// One group-scoped save_memory: its subject, normalized content and evidence.
pub(super) struct Claim<'a> {
    pub subject: Reference,
    pub explicit: bool,
    pub content: &'a str,
    pub evidence: &'a tools::Evidence,
}
async fn source_actor(
    db: &mut SqliteConnection,
    r: &Reader,
    event: i64,
    reference: &Reference,
    exec: &str,
) -> Result<(facts::Subject, &'static str)> {
    let (actor,group):(String,String)=sqlx::query_as(
        "SELECT e.raw_actor,g.space FROM events e JOIN entries g ON g.id=e.entry_id AND g.scope='group' AND g.closed_at IS NULL
         JOIN assignments speaker ON speaker.id=e.actor_stage AND speaker.kind='person' AND speaker.original_person=e.raw_actor AND speaker.status='active'
         JOIN assignments bot ON bot.id=e.bot_stage AND bot.status='active' WHERE e.id=? AND g.id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)")
         .bind(event).bind(&r.base.home).fetch_optional(&mut *db).await?.ok_or("original_group_required")?;
    // A member the original event replies to is proved by that reply.
    let reply = match reference {
        Reference::Member(selected) => group_human_reply(db, event)
            .await?
            .filter(|reply| &reply.person == selected),
        _ => None,
    };
    let (person, authority) = match (reference, reply) {
        (Reference::Group, _) => {
            return Ok((
                facts::Subject {
                    kind: "group".into(),
                    person: None,
                    space: Some(group),
                    visibility: None,
                    entry: None,
                },
                "group_report",
            ));
        }
        (Reference::Speaker, _) => (actor, "explicit"),
        (Reference::Member(_), Some(reply)) => {
            let root: String =
                sqlx::query_scalar("SELECT coalesce(current_root,id) FROM persons WHERE id=?")
                    .bind(&reply.person)
                    .fetch_one(&mut *db)
                    .await?;
            sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
                .bind(exec)
                .bind(reply.event)
                .execute(&mut *db)
                .await?;
            (
                reply.person,
                if root == r.root {
                    "explicit"
                } else {
                    "third_party"
                },
            )
        }
        (Reference::Member(selected), None) => {
            // Only admitted human Assignment IDs from this event qualify. Exclude the
            // original speaker (and their merged identities); never resolve a display label.
            let unresolved:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM events e JOIN json_each(e.mentions) m LEFT JOIN assignments s ON s.id=json_extract(m.value,'$.assignment') LEFT JOIN persons p ON p.id=s.original_person LEFT JOIN persons root ON root.id=coalesce(p.current_root,p.id) WHERE e.id=? AND (s.id IS NULL OR (s.id!=e.bot_stage AND (s.kind!='person' OR p.id IS NULL OR p.id IS NOT json_extract(m.value,'$.original') OR NOT p.enabled OR NOT root.enabled))))")
                .bind(event).fetch_one(&mut *db).await?;
            if unresolved {
                return Err("unproved_group_mention".into());
            }
            let people:Vec<String>=sqlx::query_scalar("SELECT DISTINCT p.id FROM events e JOIN json_each(e.mentions) m JOIN assignments s ON s.id=json_extract(m.value,'$.assignment') AND s.kind='person' JOIN persons p ON p.id=s.original_person AND p.id=json_extract(m.value,'$.original') JOIN persons root ON root.id=coalesce(p.current_root,p.id) WHERE e.id=? AND p.enabled AND root.enabled AND root.id!=? ORDER BY p.id").bind(event).bind(&r.root).fetch_all(&mut *db).await?;
            let person = people
                .into_iter()
                .find(|p| p == selected)
                .ok_or("unproved_group_subject")?;
            (person, "third_party")
        }
    };
    Ok((
        facts::Subject {
            kind: "person_group".into(),
            person: Some(person),
            space: Some(group),
            visibility: None,
            entry: None,
        },
        authority,
    ))
}

pub(super) async fn apply(
    db: &mut SqliteConnection,
    r: &Reader,
    exec: &str,
    op: &str,
    claim: Claim<'_>,
    patch: metadata::Patch,
) -> Result<Value> {
    let group_report = matches!(claim.subject, Reference::Group);
    let source = tools::original_event(db, exec, op, claim.evidence).await?;
    let evidence::Source::Event { id: event, .. } = &source else {
        return Err("original_group_event_required".into());
    };
    let mut proof = evidence::resolve(db, r, &r.actor, &source).await?;
    let replied = match &claim.subject {
        Reference::Member(selected) => group_human_reply(db, *event)
            .await?
            .is_some_and(|reply| &reply.person == selected),
        _ => false,
    };
    let (subject, authority) = source_actor(db, r, *event, &claim.subject, exec).await?;
    let authority = if authority == "explicit" && !claim.explicit {
        "self_report"
    } else {
        authority
    };
    if replied {
        proof.execution = Some(exec.into());
    }
    let key = patch.memory_key.as_deref().ok_or("memory_key required")?;
    if claim.content.is_empty()
        || key.trim().is_empty()
        || patch
            .category
            .as_deref()
            .is_none_or(|c| c.trim().is_empty())
    {
        return Err("memory_content_key_and_category_required".into());
    }
    let id = facts::insert_fact(db, exec, &subject, "subject", key).await?;
    sqlx::query(
        "INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES(?,1,?,?,?)",
    )
    .bind(&id)
    .bind(claim.content)
    .bind(0.9)
    .bind(exec)
    .execute(&mut *db)
    .await?;
    metadata::apply(db, &id, &patch).await?;
    metadata::temporal(db, &id, exec, &patch, true).await?;
    evidence::attach(db, &id, proof).await?;
    if group_report {
        sqlx::query(
            "UPDATE memory_evidence SET relation='group_statement' WHERE fact=? AND event=?",
        )
        .bind(&id)
        .bind(event)
        .execute(&mut *db)
        .await?;
    } else if authority != "self_report" {
        sqlx::query("UPDATE memory_evidence SET attribution=? WHERE fact=?")
            .bind(authority)
            .bind(&id)
            .execute(&mut *db)
            .await?;
        sqlx::query("INSERT INTO memory_attributions(fact,authority,supersedes) VALUES(?,?,NULL)")
            .bind(&id)
            .bind(authority)
            .execute(&mut *db)
            .await?;
    }
    let request =
        json!({"subject":format!("{:?}", claim.subject),"content":claim.content,"key":key});
    sqlx::query("INSERT INTO memory_operations VALUES(?,?,?,?,1,'committed')")
        .bind(exec)
        .bind(op)
        .bind(scope::hash(&request))
        .bind(&id)
        .execute(&mut *db)
        .await?;
    tools::bind_sources(db, exec, &id).await?;
    let number: i64 = sqlx::query_scalar("SELECT number FROM memory_facts WHERE id=?")
        .bind(&id)
        .fetch_one(&mut *db)
        .await?;
    Ok(
        json!({"fact":id,"fact_id":number,"new_fact_id":number,"revision":1,"outcome":"committed","applied_operation":"create","reason_code":if group_report{"independent_claim"}else{"created"},"authority":authority}),
    )
}
