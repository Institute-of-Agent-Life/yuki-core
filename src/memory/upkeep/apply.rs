//! Writing a paid reply. One transaction applies an item whole or not at all, and records what it changed.
use super::{
    Item, facts,
    facts::Fact,
    material,
    output::{self, Action, Invalid, Operation},
};
use crate::{
    Result,
    identity::new_id,
    memory::{evidence, layers, metadata::normalize, scope},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::{BTreeMap, BTreeSet};

pub(super) type Done = (&'static str, Option<String>);
const APPLIED: Done = ("applied", None);

pub(super) async fn settle(db: &mut SqliteConnection, item: &Item, reply: &Value) -> Result<Done> {
    match item.kind.as_str() {
        "reflect" => reflect(db, item, reply).await,
        "distill" => distill(db, item, reply).await,
        "cluster" => consolidate(db, item, reply).await,
        "resident" | "episodes" | "profile" => select(db, item, reply).await,
        _ => Err("unknown upkeep item".into()),
    }
}

/// Episodes that are read: they are never queued again, whatever is later corrected.
pub(super) async fn close_unread(db: &mut SqliteConnection, episodes: &[Value]) -> Result<()> {
    for episode in episodes {
        sqlx::query("DELETE FROM memory_distill_unread WHERE fact=(SELECT id FROM memory_facts WHERE number=? AND revision=?)")
            .bind(episode[0].as_i64()).bind(episode[1].as_i64()).execute(&mut *db).await?;
    }
    Ok(())
}

// ------------------------------------------------------------------ the changes themselves

/// The recorded state of these facts, without any text.
async fn snapshot(db: &mut SqliteConnection, numbers: &BTreeSet<i64>) -> Result<Value> {
    let rows = sqlx::query(
        "SELECT f.number,f.status,f.revision,f.fact_key,f.title,d.category,coalesce(d.importance,3) AS importance,d.valid_from,d.valid_until,
          EXISTS(SELECT 1 FROM memory_conflict_flags c WHERE c.fact=f.id AND c.role='original') AS contested,
          (SELECT group_concat(id) FROM (SELECT id FROM memory_evidence WHERE fact=f.id ORDER BY id)) AS proofs
         FROM memory_facts f LEFT JOIN extract_fact_details d ON d.fact=f.id
         WHERE f.number IN(SELECT value FROM json_each(?)) ORDER BY f.number",
    )
    .bind(serde_json::to_string(numbers)?)
    .fetch_all(db)
    .await?;
    let mut states = vec![];
    for row in rows {
        let text = |name: &str| row.try_get::<Option<String>, _>(name);
        states.push(json!({"fact":row.try_get::<i64,_>("number")?,"status":row.try_get::<&str,_>("status")?,"revision":row.try_get::<i64,_>("revision")?,
            "importance":row.try_get::<i64,_>("importance")?,"contested":row.try_get::<bool,_>("contested")?,
            "rest":scope::hash(&json!([text("fact_key")?,text("title")?,text("category")?,text("valid_from")?,text("valid_until")?,text("proofs")?]))}));
    }
    Ok(json!(states))
}

/// One recorded operation of an item: the facts it touches before and after, and the evidence it adds.
struct Journal {
    kind: &'static str,
    key: String,
    ordinal: i64,
    before: Value,
    /// The highest evidence row before the operation.
    mark: i64,
    facts: BTreeSet<i64>,
}
impl Journal {
    async fn open(
        db: &mut SqliteConnection,
        item: &Item,
        ordinal: usize,
        kind: &'static str,
        facts: impl IntoIterator<Item = i64>,
    ) -> Result<Self> {
        let facts: BTreeSet<i64> = facts.into_iter().collect();
        Ok(Self {
            kind,
            key: format!("{}:{ordinal}", item.id),
            ordinal: i64::try_from(ordinal)?,
            before: snapshot(db, &facts).await?,
            mark: sqlx::query_scalar("SELECT coalesce(max(id),0) FROM memory_evidence")
                .fetch_one(&mut *db)
                .await?,
            facts,
        })
    }
    async fn close(self, db: &mut SqliteConnection, item: &Item, created: &[i64]) -> Result<bool> {
        let mut facts = self.facts;
        facts.extend(created);
        let after = snapshot(db, &facts).await?;
        if after == self.before {
            return Ok(false);
        }
        let added: Vec<i64> = sqlx::query_scalar("SELECT e.id FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact WHERE e.id>? AND f.number IN(SELECT value FROM json_each(?))")
            .bind(self.mark).bind(serde_json::to_string(&facts)?).fetch_all(&mut *db).await?;
        sqlx::query("INSERT INTO memory_upkeep_operations(item,ordinal,kind,before,after,evidence) VALUES(?,?,?,?,?,?)")
            .bind(&item.id).bind(self.ordinal).bind(self.kind).bind(self.before.to_string()).bind(after.to_string())
            .bind(serde_json::to_string(&added)?).execute(&mut *db).await?;
        for number in facts {
            receipt(db, &item.execution, &self.key, number, self.kind).await?;
        }
        Ok(true)
    }
}
async fn receipt(
    db: &mut SqliteConnection,
    execution: &str,
    key: &str,
    number: i64,
    outcome: &str,
) -> Result<()> {
    sqlx::query("INSERT INTO memory_operations SELECT ?1,?2||':'||number,?3,id,revision,?4 FROM memory_facts WHERE number=?5")
        .bind(execution).bind(format!("upkeep:{key}")).bind(scope::hash(&json!([key, outcome, number]))).bind(outcome).bind(number)
        .execute(db).await?;
    Ok(())
}

/// Move a fact to its next revision. No body is a retraction; the earlier revisions keep their text.
async fn revise(
    db: &mut SqliteConnection,
    execution: &str,
    fact: &str,
    revision: i64,
    body: Option<&str>,
    confidence: Option<f64>,
) -> Result<()> {
    let status = if body.is_some() {
        "active"
    } else {
        "retracted"
    };
    let done = sqlx::query("UPDATE memory_facts SET revision=revision+1,status=? WHERE id=? AND revision=? AND status<>'erased'")
        .bind(status).bind(fact).bind(revision).execute(&mut *db).await?;
    if done.rows_affected() != 1 {
        return Err("facts_changed".into());
    }
    sqlx::query(
        "INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES(?,?,?,?,?)",
    )
    .bind(fact)
    .bind(revision + 1)
    .bind(body)
    .bind(confidence)
    .bind(execution)
    .execute(db)
    .await?;
    Ok(())
}
async fn clear(db: &mut SqliteConnection, fact: &str) -> Result<()> {
    sqlx::query("DELETE FROM memory_conflict_flags WHERE fact=?")
        .bind(fact)
        .execute(db)
        .await?;
    Ok(())
}
async fn supersede(
    db: &mut SqliteConnection,
    item: &Item,
    key: &str,
    source: &Fact,
    target: &str,
) -> Result<()> {
    revise(
        db,
        &item.execution,
        &source.id,
        source.revision,
        None,
        source.confidence,
    )
    .await?;
    clear(db, &source.id).await?;
    sqlx::query("INSERT INTO memory_equivalences(source,target,source_revision,target_revision,execution,operation)
        SELECT ?1,id,?2,revision,?3,?4||':'||?5 FROM memory_facts WHERE id=?6")
        .bind(&source.id).bind(source.revision + 1).bind(&item.execution).bind(key).bind(source.number).bind(target).execute(db).await?;
    Ok(())
}
async fn copy_evidence(db: &mut SqliteConnection, from: &str, to: &str) -> Result<()> {
    sqlx::query("INSERT OR IGNORE INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,event,quote,attribution,relation)
        SELECT ?1,kind,source_key,source_version,entry,author,origin_execution,event,quote,attribution,relation FROM memory_evidence WHERE fact=?2 AND quote IS NOT NULL ORDER BY id")
        .bind(to).bind(from).execute(db).await?;
    Ok(())
}
struct Text<'a> {
    body: &'a str,
    title: Option<&'a str>,
    importance: i64,
}
/// A new fact with the anchor's identity that takes over these sources and their evidence.
async fn replace(
    db: &mut SqliteConnection,
    item: &Item,
    anchor: &Fact,
    sources: &[&Fact],
    text: Text<'_>,
) -> Result<(String, i64)> {
    let body = normalize(text.body);
    if body.is_empty() {
        return Err("empty_content".into());
    }
    let id = new_id(db).await?;
    sqlx::query("INSERT INTO memory_facts(id,kind,person,space,visibility,visibility_entry,fact_key,created_execution,status,title)
        SELECT ?1,kind,person,space,visibility,visibility_entry,fact_key,?2,'active',?3 FROM memory_facts WHERE id=?4")
        .bind(&id).bind(&item.execution).bind(text.title.or(anchor.title.as_deref())).bind(&anchor.id).execute(&mut *db).await?;
    sqlx::query(
        "INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES(?,1,?,?,?)",
    )
    .bind(&id)
    .bind(body)
    .bind(anchor.confidence)
    .bind(&item.execution)
    .execute(&mut *db)
    .await?;
    let from = sources
        .iter()
        .filter_map(|f| f.from.as_ref())
        .min()
        .or(anchor.from.as_ref());
    let until = if sources.iter().any(|f| f.until.is_none()) {
        None
    } else {
        sources.iter().filter_map(|f| f.until.as_ref()).max()
    };
    details(
        db,
        &id,
        anchor.category.as_deref(),
        &anchor.sort,
        text.importance,
        from.map(String::as_str),
        until.map(String::as_str),
    )
    .await?;
    // What it was made from is read already.
    sqlx::query("DELETE FROM memory_distill_unread WHERE fact=?")
        .bind(&id)
        .execute(&mut *db)
        .await?;
    sqlx::query("INSERT INTO memory_attributions(fact,authority) SELECT ?,authority FROM memory_attributions WHERE fact=? AND authority='third_party'")
        .bind(&id).bind(&anchor.id).execute(&mut *db).await?;
    for source in sources {
        copy_evidence(db, &source.id, &id).await?;
    }
    let number = sqlx::query_scalar("SELECT number FROM memory_facts WHERE id=?")
        .bind(&id)
        .fetch_one(db)
        .await?;
    Ok((id, number))
}
#[allow(clippy::too_many_arguments)]
async fn details(
    db: &mut SqliteConnection,
    fact: &str,
    category: Option<&str>,
    kind: &str,
    importance: i64,
    from: Option<&str>,
    until: Option<&str>,
) -> Result<()> {
    sqlx::query("INSERT INTO extract_fact_details(fact,category,kind,importance,temporal_mode,valid_from,valid_until) VALUES(?,?,?,?,?,?,?)")
        .bind(fact).bind(category).bind(kind).bind(importance)
        .bind(if until.is_some() { "temporary" } else { "persistent" }).bind(from).bind(until).execute(db).await?;
    Ok(())
}

// ------------------------------------------------------------------ consolidation

/// The fact that keeps its place: an explicit one, else the one the action names, else the oldest.
fn anchor<'a>(action: &Action, sources: &[&'a Fact], all: &BTreeMap<String, Fact>) -> &'a Fact {
    let named = action
        .anchor_ref
        .as_ref()
        .filter(|_| matches!(action.operation, Operation::Merge | Operation::Resolve))
        .and_then(|name| all.get(name))
        .map(|fact| fact.number);
    let first = oldest(sources);
    sources
        .iter()
        .find(|f| f.explicit)
        .or_else(|| sources.iter().find(|f| Some(f.number) == named))
        .copied()
        .unwrap_or(first)
}
fn oldest<'a>(sources: &[&'a Fact]) -> &'a Fact {
    let mut first = sources[0];
    for fact in sources {
        if fact.number < first.number {
            first = *fact;
        }
    }
    first
}

async fn consolidate(db: &mut SqliteConnection, item: &Item, reply: &Value) -> Result<Done> {
    let actions = output::actions(reply)?;
    let names: BTreeMap<String, i64> = serde_json::from_value(item.aliases["facts"].clone())?;
    let mut numbers: Vec<i64> = names.values().copied().collect();
    numbers.sort_unstable();
    let Some(found) = facts::exactly(db, &numbers).await? else {
        return Err("facts_changed".into());
    };
    if item.aliases["fingerprint"] != facts::fingerprint(&found) {
        return Err("facts_changed".into());
    }
    let all: BTreeMap<String, Fact> = names
        .iter()
        .filter_map(|(name, number)| {
            Some((
                name.clone(),
                found.iter().find(|f| f.number == *number)?.clone(),
            ))
        })
        .collect();
    let mut changed = false;
    for (ordinal, action) in actions.iter().enumerate() {
        // A memory the model invented says nothing about the others: only its action is dropped.
        if !action.source_refs.iter().all(|name| all.contains_key(name)) {
            continue;
        }
        let consumed = action.consumed();
        let sources: Vec<&Fact> = consumed.iter().filter_map(|name| all.get(name)).collect();
        if sources.is_empty() {
            continue;
        }
        changed |= act(db, item, ordinal, action, &sources, &all).await?;
    }
    Ok(if changed {
        APPLIED
    } else {
        ("applied", Some("kept".into()))
    })
}

async fn act(
    db: &mut SqliteConnection,
    item: &Item,
    ordinal: usize,
    action: &Action,
    sources: &[&Fact],
    all: &BTreeMap<String, Fact>,
) -> Result<bool> {
    let explicit = sources.iter().filter(|f| f.explicit).count();
    let refused = match action.operation {
        Operation::Contest | Operation::Synthesize | Operation::Recompose => explicit > 0,
        Operation::Merge | Operation::Resolve => explicit > 1,
        Operation::Keep => false,
    };
    if refused {
        return Err("explicit_memory".into());
    }
    let kept = anchor(action, sources, all);
    let mut touched: BTreeSet<i64> = sources.iter().map(|f| f.number).collect();
    if action.operation == Operation::Keep {
        facts::checkpoint(db, sources.iter().copied()).await?;
        return Ok(false);
    }
    let journal = Journal::open(
        db,
        item,
        ordinal,
        action.operation.name(),
        touched.iter().copied(),
    )
    .await?;
    let key = journal.key.clone();
    let mut created = vec![];
    match action.operation {
        Operation::Keep => {}
        Operation::Merge => {
            for source in sources.iter().filter(|f| f.number != kept.number) {
                copy_evidence(db, &source.id, &kept.id).await?;
                supersede(db, item, &key, source, &kept.id).await?;
            }
        }
        Operation::Synthesize => {
            let text = Text {
                body: action.content.as_deref().unwrap_or_default(),
                title: None,
                importance: action.importance.unwrap_or(kept.importance),
            };
            let (id, number) = replace(db, item, kept, sources, text).await?;
            created.push(number);
            for source in sources {
                supersede(db, item, &key, source, &id).await?;
            }
        }
        Operation::Recompose => {
            let mut left: BTreeSet<&String> = BTreeSet::new();
            for part in &action.outputs {
                let from: Vec<&Fact> = part
                    .source_refs
                    .iter()
                    .filter_map(|name| all.get(name))
                    .collect();
                let first = oldest(&from);
                let text = Text {
                    body: &part.content,
                    title: part.focus.as_deref().filter(|_| first.sort == "episode"),
                    importance: part.importance,
                };
                let (id, number) = replace(db, item, first, &from, text).await?;
                created.push(number);
                for name in &part.source_refs {
                    // A source named by several outputs is followed to the first of them.
                    if left.insert(name)
                        && let Some(source) = all.get(name)
                    {
                        supersede(db, item, &key, source, &id).await?;
                    }
                }
            }
        }
        Operation::Contest => {
            for source in sources {
                sqlx::query("INSERT INTO memory_conflict_flags(fact,role) VALUES(?,'original') ON CONFLICT(fact) DO NOTHING")
                    .bind(&source.id).execute(&mut *db).await?;
            }
        }
        Operation::Resolve => {
            for source in sources.iter().filter(|f| f.number != kept.number) {
                revise(
                    db,
                    &item.execution,
                    &source.id,
                    source.revision,
                    None,
                    source.confidence,
                )
                .await?;
                clear(db, &source.id).await?;
            }
            if !kept.explicit {
                clear(db, &kept.id).await?;
            }
        }
    }
    let changed = journal.close(db, item, &created).await?;
    touched.extend(&created);
    let now = facts::load(db, Some(&touched.into_iter().collect::<Vec<_>>())).await?;
    facts::checkpoint(db, now.values()).await?;
    Ok(changed)
}

// ------------------------------------------------------------------ new facts

struct New<'a> {
    kind: &'a str,
    person: Option<&'a str>,
    space: Option<&'a str>,
    visibility: &'a str,
    entry: Option<&'a str>,
    key: &'a str,
    title: Option<String>,
    body: &'a str,
}
async fn create(db: &mut SqliteConnection, item: &Item, new: New<'_>) -> Result<(String, i64)> {
    let id = new_id(db).await?;
    sqlx::query("INSERT INTO memory_facts(id,kind,person,space,visibility,visibility_entry,fact_key,created_execution,status,title) VALUES(?,?,?,?,?,?,?,?,'active',?)")
        .bind(&id).bind(new.kind).bind(new.person).bind(new.space).bind(new.visibility).bind(new.entry).bind(new.key)
        .bind(&item.execution).bind(new.title).execute(&mut *db).await?;
    sqlx::query(
        "INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES(?,1,?,0.9,?)",
    )
    .bind(&id)
    .bind(new.body)
    .bind(&item.execution)
    .execute(&mut *db)
    .await?;
    let number = sqlx::query_scalar("SELECT number FROM memory_facts WHERE id=?")
        .bind(&id)
        .fetch_one(db)
        .await?;
    Ok((id, number))
}

/// The proofs of a cited message set, or None when one of them no longer says it.
async fn proofs(
    db: &mut SqliteConnection,
    cited: &[&Value],
) -> Result<Option<Vec<evidence::Proof>>> {
    let mut found = vec![];
    for source in cited {
        let event = source["event"].as_i64().ok_or("cited message")?;
        let quote = source["quote"].as_str().unwrap_or_default();
        if quote.trim().is_empty() || material::message(db, event).await?.is_none() {
            return Ok(None);
        }
        let Some(proof) = evidence::find_quote(db, event, quote).await? else {
            return Ok(None);
        };
        found.push(proof);
    }
    Ok(Some(found))
}

#[allow(clippy::too_many_lines)]
async fn distill(db: &mut SqliteConnection, item: &Item, reply: &Value) -> Result<Done> {
    let results = output::distilled(reply)?;
    let episodes = item.aliases["episodes"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    let numbers: Vec<i64> = episodes.iter().filter_map(|e| e[0].as_i64()).collect();
    let live = material::unread(db, &numbers).await?;
    let same = live.len() == episodes.len()
        && live
            .iter()
            .all(|(number, _, revision)| episodes.contains(&json!([number, revision])));
    if !same {
        return Err("episodes_changed".into());
    }
    let (_, episode, revision) = live.last().ok_or("episodes_changed")?.clone();
    let space = item.aliases["space"].as_str();
    let mut updated = BTreeSet::new();
    let mut dropped = 0usize;
    for (ordinal, result) in results.iter().enumerate() {
        let person = item.aliases["people"][&result.subject].as_str();
        let group = result.subject == "group" && space.is_some();
        // Yuki's own messages are no evidence rows here, so nothing about Yuki has any.
        if person.is_none() && !group {
            dropped += 1;
            continue;
        }
        let mut cited = vec![];
        let mut known = !result.evidence.is_empty();
        for name in &result.evidence {
            let source = &item.aliases["events"][name];
            if source.is_null() {
                known = false;
            } else if (group || source["person"].as_str() == person) && !cited.contains(&source) {
                cited.push(source);
            }
        }
        let supported = if known && !cited.is_empty() {
            proofs(db, &cited).await?
        } else {
            None
        };
        let Some(proofs) = supported else {
            dropped += 1;
            continue;
        };
        let body = normalize(&result.content);
        let target = match &result.updates {
            None => None,
            Some(name) => {
                let shown = &item.aliases["memories"][name];
                let fact = match shown["number"].as_i64() {
                    Some(number) => facts::load(db, Some(&[number])).await?.remove(&number),
                    None => None,
                };
                let fact = fact.filter(|f| {
                    shown["signature"] == f.signature.as_str()
                        && shown["locked"] != true
                        && shown["subject"] == result.subject.as_str()
                });
                match fact {
                    Some(fact) if updated.insert(fact.number) => Some(fact),
                    _ => {
                        dropped += 1;
                        continue;
                    }
                }
            }
        };
        let (fact, number, next) = if let Some(old) = target {
            let journal = Journal::open(db, item, ordinal, "correct", [old.number]).await?;
            revise(
                db,
                &item.execution,
                &old.id,
                old.revision,
                Some(&body),
                Some(0.9),
            )
            .await?;
            sqlx::query("INSERT INTO extract_fact_details(fact,kind,importance) VALUES(?,?,?) ON CONFLICT(fact) DO UPDATE SET importance=excluded.importance")
                .bind(&old.id).bind(&old.sort).bind(result.importance).execute(&mut *db).await?;
            for proof in proofs {
                evidence::attach(db, &old.id, proof).await?;
            }
            journal.close(db, item, &[]).await?;
            (old.id, old.number, old.revision + 1)
        } else {
            let here = group || result.this_group_only && space.is_some();
            let kind = if group {
                "group"
            } else if here {
                "person_group"
            } else {
                "person"
            };
            let place = space.filter(|_| here);
            let repeated: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM memory_facts f JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision LEFT JOIN persons p ON p.id=f.person
                 WHERE f.status='active' AND f.kind=? AND f.space IS ? AND coalesce(p.current_root,p.id) IS ? AND trim(v.body)=?)",
            )
            .bind(kind)
            .bind(place)
            .bind(person)
            .bind(&body)
            .fetch_one(&mut *db)
            .await?;
            if repeated {
                dropped += 1;
                continue;
            }
            let journal = Journal::open(db, item, ordinal, "create", []).await?;
            let new = New {
                kind,
                person,
                space: place,
                visibility: "subject",
                entry: None,
                key: &result.kind,
                title: None,
                body: &body,
            };
            let (id, number) = create(db, item, new).await?;
            details(
                db,
                &id,
                Some(&result.kind),
                &result.kind,
                result.importance,
                None,
                None,
            )
            .await?;
            for proof in proofs {
                evidence::attach(db, &id, proof).await?;
            }
            journal.close(db, item, &[number]).await?;
            (id, number, 1)
        };
        sqlx::query("INSERT INTO memory_distill_results VALUES(?,?,?,?,?)")
            .bind(format!("upkeep:{}:{number}", item.id))
            .bind(&episode)
            .bind(revision)
            .bind(&fact)
            .bind(next)
            .execute(&mut *db)
            .await?;
    }
    close_unread(db, &episodes).await?;
    Ok((
        "applied",
        (dropped > 0).then(|| format!("dropped:{dropped}")),
    ))
}

async fn reflect(db: &mut SqliteConnection, item: &Item, reply: &Value) -> Result<Done> {
    let episodes = output::episodes(reply)?;
    let entry = item.aliases["entry"].as_str().ok_or("conversation")?;
    let visibility = item.aliases["visibility"].as_str().ok_or("visibility")?;
    let sources = &item.aliases["events"];
    if episodes
        .iter()
        .flat_map(|e| &e.passages)
        .flat_map(|p| &p.evidence_refs)
        .any(|name| sources[name].is_null())
    {
        return Err(Invalid("unknown_evidence").into());
    }
    for (ordinal, episode) in episodes.iter().enumerate() {
        let mut cited: Vec<&Value> = vec![];
        for name in episode.passages.iter().flat_map(|p| &p.evidence_refs) {
            if !cited.contains(&&sources[name]) {
                cited.push(&sources[name]);
            }
        }
        cited.sort_by_key(|source| source["event"].as_i64());
        let Some(proofs) = proofs(db, &cited).await? else {
            return Err("messages_changed".into());
        };
        let ends = (&cited[0]["event"], &cited[cited.len() - 1]["event"]);
        let key = format!(
            "self_episode:{}",
            &scope::hash(&json!([entry, ends.0, ends.1, ordinal]))[..24]
        );
        let content = episode
            .passages
            .iter()
            .map(|p| p.content.trim())
            .collect::<Vec<_>>()
            .join("\n");
        let at: Option<String> = sqlx::query_scalar("SELECT strftime('%Y-%m-%dT%H:%M:%S+00:00',coalesce(occurred_at,observed_at)/1000,'unixepoch') FROM events WHERE id=?")
            .bind(ends.1.as_i64()).fetch_one(&mut *db).await?;
        let journal = Journal::open(db, item, ordinal, "create", []).await?;
        let new = New {
            kind: "self",
            person: None,
            space: None,
            visibility,
            entry: Some(entry),
            key: &key,
            title: episode
                .title
                .as_deref()
                .map(normalize)
                .filter(|title| !title.is_empty()),
            body: &content,
        };
        let (id, number) = create(db, item, new).await?;
        details(
            db,
            &id,
            Some("self_episode"),
            "episode",
            episode.importance,
            at.as_deref(),
            None,
        )
        .await?;
        for proof in proofs {
            evidence::attach(db, &id, proof).await?;
        }
        journal.close(db, item, &[number]).await?;
    }
    let through = item.aliases["through"].as_i64().ok_or("cursor")?;
    super::advance(db, entry, through).await?;
    Ok(if episodes.is_empty() {
        ("applied", Some("nothing_kept".into()))
    } else {
        APPLIED
    })
}

// ------------------------------------------------------------------ selections

async fn select(db: &mut SqliteConnection, item: &Item, reply: &Value) -> Result<Done> {
    let run = item.dream.clone().ok_or("no Dream run")?;
    let outcome = if item.kind == "profile" {
        let mut responses = vec![];
        if !item.aliases["first"].is_null() {
            responses.push(item.aliases["first"].clone());
        }
        responses.push(reply.clone());
        json!({"profiles":[{"person_id":item.aliases["person_id"],"audience":item.aliases["audience"],"base_version":item.aliases["base_version"],
            "signature":item.aliases["signature"],"profile":null,"responses":responses}]})
    } else {
        let names = output::selected(reply)?;
        let distinct: BTreeSet<&String> = names.iter().collect();
        if distinct.len() != names.len() || names.len() > 10 {
            return Err("duplicate_or_too_many".into());
        }
        let chosen: Vec<i64> = names
            .iter()
            .map(|name| item.aliases["facts"][name].as_i64())
            .collect::<Option<_>>()
            .ok_or("unknown_alias")?;
        if item.kind == "resident" {
            let space = item.aliases["space"].as_str().ok_or("group")?;
            json!({"resident":{space:{"offered":item.aliases["offered"],"selected":chosen}}})
        } else {
            let owner = item.aliases["owner"].as_str().ok_or("audience")?;
            json!({"episodes":{owner:{"offered":item.aliases["offered"],"selected":chosen,"reason":"dream"}}})
        }
    };
    let done = stage(db, &run, outcome).await?;
    let Some(code) = done["profiles"][0]["code"].as_str() else {
        return Ok(APPLIED);
    };
    if code == "schema_validation" && item.attempt == 1 {
        return Err(Invalid("schema_validation").into());
    }
    Ok(("failed", Some(code.to_owned())))
}
pub(super) async fn stage(db: &mut SqliteConnection, run: &str, outcome: Value) -> Result<Value> {
    layers::apply(
        db,
        &layers::Change::DreamStage {
            run: run.into(),
            outcome: Box::new(serde_json::from_value(outcome)?),
        },
    )
    .await
}

// ------------------------------------------------------------------ rollback

/// Undo one applied operation, unless a fact it touched has changed since. The facts it created are retracted, the ones
/// it replaced come back with the text they had. An episode that was read stays read.
pub(super) async fn rollback(db: &mut SqliteConnection, operation: i64) -> Result<Value> {
    let row = sqlx::query(
        "SELECT o.item,o.ordinal,o.before,o.after,o.evidence,o.rolled_back_at,i.execution FROM memory_upkeep_operations o
         JOIN memory_upkeep_items i ON i.id=o.item WHERE o.id=?",
    )
    .bind(operation)
    .fetch_one(&mut *db)
    .await?;
    let answer = |done: bool, reason: Option<&str>| json!({"operation":operation,"rolled_back":done,"reason":reason});
    if row.try_get::<Option<&str>, _>("rolled_back_at")?.is_some() {
        return Ok(answer(false, Some("already_rolled_back")));
    }
    let execution: String = row.try_get("execution")?;
    let key = format!(
        "{}:{}",
        row.try_get::<&str, _>("item")?,
        row.try_get::<i64, _>("ordinal")?
    );
    let before: Vec<Value> = serde_json::from_str(row.try_get("before")?)?;
    let after: Vec<Value> = serde_json::from_str(row.try_get("after")?)?;
    let touched: BTreeSet<i64> = after.iter().filter_map(|s| s["fact"].as_i64()).collect();
    if snapshot(db, &touched).await? != json!(after) {
        return Ok(answer(false, Some("changed_since")));
    }
    sqlx::query("DELETE FROM memory_equivalences WHERE execution=? AND operation LIKE ?||':%'")
        .bind(&execution)
        .bind(&key)
        .execute(&mut *db)
        .await?;
    sqlx::query("DELETE FROM memory_evidence WHERE id IN(SELECT value FROM json_each(?)) AND fact IN(SELECT id FROM memory_facts WHERE number IN(SELECT value FROM json_each(?)))")
        .bind(row.try_get::<&str, _>("evidence")?)
        .bind(serde_json::to_string(&before.iter().filter_map(|s| s["fact"].as_i64()).collect::<Vec<_>>())?)
        .execute(&mut *db).await?;
    for now in &after {
        let number = now["fact"].as_i64().ok_or("recorded fact")?;
        let revision = now["revision"].as_i64().ok_or("recorded revision")?;
        let id: String = sqlx::query_scalar("SELECT id FROM memory_facts WHERE number=?")
            .bind(number)
            .fetch_one(&mut *db)
            .await?;
        let Some(old) = before.iter().find(|s| s["fact"] == number) else {
            revise(db, &execution, &id, revision, None, None).await?;
            clear(db, &id).await?;
            receipt(db, &execution, &format!("{key}:undo"), number, "rollback").await?;
            continue;
        };
        if old["revision"] != now["revision"] {
            let (body, confidence): (Option<String>, Option<f64>) = sqlx::query_as(
                "SELECT body,confidence FROM memory_versions WHERE fact=? AND revision=?",
            )
            .bind(&id)
            .bind(old["revision"].as_i64())
            .fetch_one(&mut *db)
            .await?;
            let body = body.ok_or("earlier_text_unavailable")?;
            revise(db, &execution, &id, revision, Some(&body), confidence).await?;
            sqlx::query("UPDATE extract_fact_details SET importance=? WHERE fact=?")
                .bind(old["importance"].as_i64())
                .bind(&id)
                .execute(&mut *db)
                .await?;
        }
        if old["contested"] == true {
            sqlx::query("INSERT INTO memory_conflict_flags(fact,role) VALUES(?,'original') ON CONFLICT(fact) DO NOTHING")
                .bind(&id).execute(&mut *db).await?;
        } else {
            clear(db, &id).await?;
        }
        receipt(db, &execution, &format!("{key}:undo"), number, "rollback").await?;
    }
    sqlx::query("UPDATE memory_upkeep_operations SET rolled_back_at=CURRENT_TIMESTAMP WHERE id=?")
        .bind(operation)
        .execute(&mut *db)
        .await?;
    // The next night looks at them again only when something else changes.
    let restored = facts::load(db, Some(&touched.into_iter().collect::<Vec<_>>())).await?;
    facts::checkpoint(db, restored.values()).await?;
    Ok(answer(true, None))
}
