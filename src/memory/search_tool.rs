use super::{extract, retrieve, scope, tools::bind_sources};
use crate::{Result, store::Store, tools::contract::Refusal};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// Whose memories a search reads: SELF, one person, or one group.
#[derive(Default)]
pub(crate) struct Target {
    pub(crate) scope: String,
    pub(crate) subject_ref: Option<String>,
    pub(crate) display_name: Option<String>,
    pub(crate) person_id: Option<String>,
    pub(crate) space_name: Option<String>,
    pub(crate) space_id: Option<String>,
}
impl Target {
    pub(crate) fn scope(kind: &str) -> Self {
        Self {
            scope: kind.into(),
            ..Self::default()
        }
    }
    pub(super) async fn select(
        &self,
        db: &mut SqliteConnection,
        r: &scope::Reader,
        exec: &str,
        ids: &str,
    ) -> Result<String> {
        let spaces = serde_json::to_string(&r.base.entries)?;
        let space = match (&self.space_id, &self.space_name) {
            (None, None) => None,
            (id, name) if id.is_some() != name.is_some() => {
                let found:Vec<String> = sqlx::query_scalar("SELECT DISTINCT d.space FROM entries d JOIN json_each(?1) a ON a.value=d.id WHERE d.scope='group' AND (d.space=?2 OR d.space=(SELECT space_key FROM contact_spaces WHERE id=lower(?2)) OR (?3<>'' AND EXISTS(SELECT 1 FROM contact_spaces s WHERE (s.space_key=d.space OR s.id=lower(d.space)) AND s.name=?3))) ORDER BY d.space LIMIT 2").bind(&spaces).bind(id).bind(name).fetch_all(&mut *db).await?;
                let [one] = found.as_slice() else {
                    return Err(Refusal::new("permission_denied", "没有该群记忆的读取授权").into());
                };
                Some(one.clone())
            }
            _ => return Err("use a single group selector".into()),
        };
        let people = [&self.person_id, &self.display_name, &self.subject_ref]
            .into_iter()
            .flatten()
            .count();
        let person = match self.scope.as_str() {
            "person" if people == 1 => {
                let raw = if let Some(id) = &self.person_id {
                    id.clone()
                } else if let Some(name) = &self.display_name {
                    let found:Vec<String>=sqlx::query_scalar("SELECT DISTINCT coalesce(p.current_root,p.id) FROM persons p WHERE p.enabled AND (coalesce(p.current_root,p.id)=?1 OR EXISTS(SELECT 1 FROM memory_group_relations a JOIN memory_group_relations b USING(space) WHERE a.person=?1 AND b.person=coalesce(p.current_root,p.id))) AND (p.name=?2 OR EXISTS(SELECT 1 FROM events e JOIN json_each(?3) a ON a.value=e.entry_id WHERE e.raw_actor=p.id AND ?2 IN(json_extract(e.envelope,'$.sender.card'),json_extract(e.envelope,'$.sender.nickname')) AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id))) LIMIT 2").bind(&r.root).bind(name).bind(&spaces).fetch_all(&mut *db).await?;
                    let [one] = found.as_slice() else {
                        return Err(
                            "person name absent or ambiguous within authorized scope".into()
                        );
                    };
                    one.clone()
                } else if self.subject_ref.as_deref() == Some("current_speaker") {
                    r.root.clone()
                } else {
                    let reference = self
                        .subject_ref
                        .as_deref()
                        .ok_or("original subject required")?;
                    let id: i64 = sqlx::query_scalar(
                        "SELECT source FROM executions WHERE id=? AND source IS NOT NULL",
                    )
                    .bind(exec)
                    .fetch_one(&mut *db)
                    .await?;
                    let event = extract::source::load(db, id, "UTC")
                        .await?
                        .ok_or("source no longer available")?;
                    let key = if reference == "replied_message_author" {
                        "reply_author"
                    } else if reference.starts_with("member_") {
                        reference
                    } else {
                        return Err("unsupported original subject".into());
                    };
                    event
                        .aliases
                        .get(key)
                        .ok_or("subject absent from original event")?
                        .clone()
                };
                let owner:Option<String>=sqlx::query_scalar("SELECT coalesce(p.current_root,p.id) FROM persons p JOIN persons root ON root.id=coalesce(p.current_root,p.id) WHERE p.id=?1 AND p.enabled AND root.enabled AND ((?3 IS NULL AND root.id=?2) OR (?4 AND EXISTS(SELECT 1 FROM memory_group_relations m WHERE m.person=root.id AND m.space=(SELECT space FROM entries WHERE id=?5))) OR EXISTS(SELECT 1 FROM memory_group_relations a JOIN memory_group_relations b USING(space) WHERE a.person=?2 AND b.person=root.id AND (?3 IS NULL OR a.space=?3)))").bind(raw).bind(&r.root).bind(&space).bind(r.myself).bind(&r.base.home).fetch_optional(&mut *db).await?;
                Some(owner.ok_or_else(|| {
                    Refusal::new("permission_denied", "没有本人或历史共同空间关系授权")
                })?)
            }
            "self" if people == 0 && space.is_none() => None,
            "group" if people == 0 && space.is_some() => None,
            _ => return Err("invalid memory target shape".into()),
        };
        let filtered:Vec<String>=sqlx::query_scalar("SELECT f.id FROM json_each(?1) a JOIN memory_facts f ON f.id=a.value LEFT JOIN persons p ON p.id=f.person WHERE (?2='self' AND f.kind='self') OR (?2='group' AND f.kind='group' AND f.space=?4) OR (?2='person' AND coalesce(p.current_root,p.id)=?3 AND (f.kind='person' OR (f.kind='person_group' AND (?4 IS NULL OR f.space=?4))))").bind(ids).bind(&self.scope).bind(person).bind(space).fetch_all(db).await?;
        Ok(serde_json::to_string(&filtered)?)
    }
}
/// The readable facts a search covers: its target's, or without one everything the reader may read.
/// Naming a member is the only way a SELF turn reads that member's memory of its group, so those
/// facts are added here and not in the scope every other read shares.
pub(super) async fn within(
    db: &mut SqliteConnection,
    target: Option<&Target>,
    r: &scope::Reader,
    exec: &str,
    ids: String,
) -> Result<String> {
    let own = crate::settings::get().reflection.self_memory;
    let Some(target) = target else {
        if own {
            return Ok(ids);
        }
        let others: Vec<String> = sqlx::query_scalar(
            "SELECT f.id FROM json_each(?) a JOIN memory_facts f ON f.id=a.value WHERE f.kind<>'self'",
        )
        .bind(ids)
        .fetch_all(db)
        .await?;
        return Ok(serde_json::to_string(&others)?);
    };
    if !own && target.scope == "self" {
        return Err(Refusal::new("self_memory_unavailable", "自我记忆功能未启用").into());
    }
    if !r.myself || target.scope != "person" {
        return target.select(db, r, exec, &ids).await;
    }
    let members: Vec<String> = sqlx::query_scalar(
        "SELECT f.id FROM memory_facts f JOIN persons p ON p.id=f.person JOIN persons owner ON owner.id=coalesce(p.current_root,p.id)
         WHERE f.kind='person_group' AND f.status='active' AND p.enabled AND owner.enabled
         AND f.space=(SELECT space FROM entries WHERE id=?)
         AND EXISTS(SELECT 1 FROM memory_group_relations m WHERE m.person=owner.id AND m.space=f.space)",
    )
    .bind(&r.base.home)
    .fetch_all(&mut *db)
    .await?;
    let members = serde_json::to_string(&members)?;
    target.select(db, r, exec, &members).await
}
/// One search_memory call; without a query it lists the memories the reader may see.
pub(crate) struct Request {
    pub(crate) query: Option<String>,
    pub(crate) target: Option<Target>,
    pub(crate) limit: Option<usize>,
    pub(crate) purpose: Option<String>,
    pub(crate) start_at: Option<String>,
    pub(crate) end_at: Option<String>,
    pub(crate) temporal_constraint: Option<String>,
}
impl Request {
    fn query(&self, exec: &str, actor: &str, op: &str) -> Result<retrieve::Query> {
        let limit = self
            .limit
            .unwrap_or(crate::settings::get().retrieval.context_limit);
        if !(1..=100).contains(&limit)
            || !matches!(
                self.purpose.as_deref(),
                None | Some("recall" | "background" | "continuation" | "correct" | "verify")
            )
            || !matches!(
                self.temporal_constraint.as_deref(),
                None | Some("strict" | "soft")
            )
        {
            return Err("invalid memory search intent".into());
        }
        Ok(retrieve::Query {
            execution: exec.into(),
            actor: actor.into(),
            operation: op.into(),
            text: self.query.clone().unwrap_or_default(),
            start: self.start_at.clone(),
            end: self.end_at.clone(),
            limit,
            candidates: None,
            backend: retrieve::Backend::Exact,
            explain: false,
        })
    }
}
pub(crate) async fn perform(
    store: &Store,
    exec: &str,
    actor: &str,
    op: &str,
    a: &Request,
) -> Result<()> {
    let result = async {
        let q = a.query(exec, actor, op)?;
        if a.query.is_some() {
            retrieve::scoped(store, &q, a.target.as_ref()).await
        } else {
            retrieve::recent(store, &q, a.target.as_ref()).await
        }
    }
    .await;
    crate::tools::settle(store, exec, actor, op, result).await
}
pub(crate) async fn confirm(
    db: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    request: &Request,
    v: &Value,
) -> Result<Value> {
    let reader = scope::Reader::at(db, exec, actor, false, false).await?;
    let ids = serde_json::to_string(&scope::visible(db, &reader, None, "", i64::MAX).await?)?;
    let selected = within(db, request.target.as_ref(), &reader, exec, ids).await?;
    let hits = v["items"].as_array().ok_or("invalid retrieval result")?;
    for hit in hits {
        let fact = hit["fact"].as_str().ok_or("missing original fact")?;
        let valid:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM json_each(?1) a JOIN retrieval_documents f ON f.id=a.value WHERE f.id=?2 AND f.revision=?3 AND (f.valid_until IS NULL OR julianday(f.valid_until)>julianday('now')))").bind(&selected).bind(fact).bind(hit["revision"].as_i64()).fetch_one(&mut *db).await?;
        if !valid {
            return Err("memory scope or revision changed before publication".into());
        }
    }
    for hit in hits {
        bind_sources(db, exec, hit["fact"].as_str().ok_or("invalid fact")?).await?;
    }
    // Upstream's result: each memory as the model reads it, without null fields, whether this page
    // is everything that matched, and the reasons it may not be only when there are any.
    let mut memories = Vec::with_capacity(hits.len());
    for hit in hits {
        memories.push(memory(db, hit["fact"].as_str().ok_or("invalid fact")?).await?);
    }
    let reason = if v["partial_failure"] != true && v["mode"] != "lexical-only" {
        None
    } else if v["candidate_truncated"] == true {
        Some("global_candidate_budget")
    } else if v["mode"] == "lexical-only" {
        Some("semantic_not_configured")
    } else if v["provider_failure"] == true {
        Some("semantic_degraded")
    } else {
        Some("semantic_index_incomplete")
    };
    let exhaustive = reason.is_none() && v["truncated"] == false && v["approximate"] == false;
    let mut out = json!({"memories":memories,"exhaustive":exhaustive});
    if v["truncated"] == true {
        out["truncated"] = json!(true);
    }
    if let Some(reason) = reason {
        out["partial_failure"] = json!(reason);
    }
    if v["provider_failure"] == true {
        out["semantic_degraded"] = json!(true);
    }
    if request.target.is_some() {
        out["result_scope"] = json!("explicit_targets");
    }
    Ok(out)
}
/// One memory as search_memory shows it.
pub(super) async fn memory(db: &mut SqliteConnection, fact: &str) -> Result<Value> {
    let row = sqlx::query(
        "SELECT d.number,d.scope_type,d.kind,d.content,d.importance,d.confidence,s.status,s.conflict_state,
         strftime('%Y-%m-%dT%H:%M:%S+00:00',d.created_at) AS confirmed,coalesce(p.current_root,p.id) AS person,
         (SELECT c.id FROM contact_spaces c WHERE c.space_key=d.space OR c.id=lower(d.space)) AS space,
         CASE WHEN d.valid_from IS NOT NULL THEN coalesce(strftime('%Y-%m-%dT%H:%M:%S+00:00',d.valid_from),d.valid_from) END AS occurred
         FROM retrieval_documents d JOIN memory_fact_states s ON s.id=d.id LEFT JOIN persons p ON p.id=d.person WHERE d.id=?",
    )
    .bind(fact)
    .fetch_one(db)
    .await?;
    let mut out = json!({
        "fact_id": row.try_get::<i64, _>("number")?,
        "scope": row.try_get::<String, _>("scope_type")?,
        "kind": row.try_get::<String, _>("kind")?,
        "content": row.try_get::<String, _>("content")?,
        "importance": row.try_get::<i64, _>("importance")?,
        "status": row.try_get::<String, _>("status")?,
    });
    if let Some(confidence) = row.try_get::<Option<f64>, _>("confidence")? {
        out["confidence"] = json!(confidence);
    }
    for (key, column) in [
        ("last_confirmed_at", "confirmed"),
        ("person_id", "person"),
        ("space_id", "space"),
        ("occurred_at", "occurred"),
    ] {
        if let Some(value) = row.try_get::<Option<String>, _>(column)? {
            out[key] = json!(value);
        }
    }
    let conflict: String = row.try_get("conflict_state")?;
    if conflict != "clear" {
        out["conflict"] = json!(conflict);
    }
    Ok(out)
}
