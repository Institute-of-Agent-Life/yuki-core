//! Writing a paid reply. One transaction applies an item whole or not at all, and records what it changed.
use super::{
    Item, facts,
    facts::Fact,
    material,
    output::{self, Action, Invalid, Operation},
    publish,
};
use crate::{
    Result,
    identity::new_id,
    memory::{evidence, layers, metadata::normalize, profiles, scope},
    refused,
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
    /// What a Dream had chosen of these facts, and how far it had looked.
    choices: Value,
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
            choices: layers::choices(db, &item.zone, &numbers(&facts)).await?,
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
        sqlx::query("INSERT INTO memory_upkeep_operations(item,ordinal,kind,before,after,evidence,choices,pins) VALUES(?,?,?,?,?,?,?,?)")
            .bind(&item.id).bind(self.ordinal).bind(self.kind).bind(self.before.to_string()).bind(after.to_string())
            .bind(serde_json::to_string(&added)?).bind(self.choices.to_string())
            .bind(serde_json::to_string(&layers::pins(db, &numbers(&facts)).await?)?).execute(&mut *db).await?;
        for number in facts {
            receipt(db, &item.execution, &self.key, number, self.kind).await?;
        }
        Ok(true)
    }
}
fn numbers(facts: &BTreeSet<i64>) -> Vec<i64> {
    facts.iter().copied().collect()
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

/// An execution of its own for one written version. It rests on what the version says, the words behind these facts and
/// these messages, and on nothing else the call read: forgetting a message takes what was made of it and no more.
async fn basis(
    db: &mut SqliteConnection,
    item: &str,
    facts: &[&str],
    events: &[i64],
) -> Result<String> {
    let id = new_id(db).await?;
    sqlx::query("INSERT INTO main_origins(ref,kind,conversation) SELECT 'upkeep-write:'||?1,'plugin',o.conversation FROM memory_upkeep_items i
        JOIN executions x ON x.id=i.execution JOIN main_origins o ON o.ref=x.origin WHERE i.id=?2")
        .bind(&id).bind(item).execute(&mut *db).await?;
    sqlx::query(
        "INSERT INTO executions(id,origin,state) VALUES(?1,'upkeep-write:'||?1,'completed')",
    )
    .bind(&id)
    .execute(&mut *db)
    .await?;
    for fact in facts {
        depend(db, &id, fact).await?;
    }
    for event in events {
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
            .bind(&id)
            .bind(event)
            .execute(&mut *db)
            .await?;
    }
    Ok(id)
}

/// Rest an execution on every message a fact, as it stands and as it was, rests on.
pub(super) async fn depend(db: &mut SqliteConnection, execution: &str, fact: &str) -> Result<()> {
    sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,e.id FROM events e WHERE e.id IN(SELECT event FROM memory_evidence WHERE fact=?2
          UNION SELECT x.source FROM executions x WHERE x.id IN(SELECT origin_execution FROM memory_evidence WHERE fact=?2 UNION SELECT execution FROM memory_versions WHERE fact=?2)
          UNION SELECT d.event FROM main_dependencies d WHERE d.execution IN(SELECT origin_execution FROM memory_evidence WHERE fact=?2 UNION SELECT execution FROM memory_versions WHERE fact=?2))
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)")
        .bind(execution).bind(fact).execute(db).await?;
    Ok(())
}

/// Move a fact to its next revision. No body is a retraction; the earlier revisions keep their text.
pub(super) async fn revise(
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
        return Err(refused("facts_changed"));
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
pub(super) async fn clear(db: &mut SqliteConnection, fact: &str) -> Result<()> {
    sqlx::query("DELETE FROM memory_conflict_flags WHERE fact=?")
        .bind(fact)
        .execute(db)
        .await?;
    Ok(())
}
/// Take a fact out of memory; its text stays in its history.
async fn retract(db: &mut SqliteConnection, item: &Item, fact: &Fact) -> Result<()> {
    let execution = basis(db, &item.id, &[&fact.id], &[]).await?;
    let confidence = fact.confidence;
    revise(db, &execution, &fact.id, fact.revision, None, confidence).await?;
    clear(db, &fact.id).await
}
async fn supersede(
    db: &mut SqliteConnection,
    item: &Item,
    key: &str,
    source: &Fact,
    target: &str,
) -> Result<()> {
    retract(db, item, source).await?;
    sqlx::query("INSERT INTO memory_equivalences(source,target,source_revision,target_revision,execution,operation)
        SELECT ?1,id,?2,revision,?3,?4||':'||?5 FROM memory_facts WHERE id=?6")
        .bind(&source.id).bind(source.revision + 1).bind(&item.execution).bind(key).bind(source.number).bind(target).execute(db).await?;
    Ok(())
}
pub(super) async fn copy_evidence(db: &mut SqliteConnection, from: &str, to: &str) -> Result<()> {
    sqlx::query("INSERT OR IGNORE INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,event,quote,attribution,relation)
        SELECT ?1,kind,source_key,source_version,entry,author,origin_execution,event,quote,attribution,relation FROM memory_evidence WHERE fact=?2 ORDER BY id")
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
        return Err(refused("empty_content"));
    }
    let from: Vec<&str> = sources.iter().map(|f| f.id.as_str()).collect();
    let execution = basis(db, &item.id, &from, &[]).await?;
    let id = new_id(db).await?;
    sqlx::query("INSERT INTO memory_facts(id,kind,person,space,visibility,visibility_entry,fact_key,created_execution,status,title)
        SELECT ?1,kind,person,space,visibility,visibility_entry,fact_key,?2,'active',?3 FROM memory_facts WHERE id=?4")
        .bind(&id).bind(&execution).bind(text.title.or(anchor.title.as_deref())).bind(&anchor.id).execute(&mut *db).await?;
    sqlx::query(
        "INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES(?,1,?,?,?)",
    )
    .bind(&id)
    .bind(body)
    .bind(anchor.confidence)
    .bind(&execution)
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

/// The fact that keeps its place: one a person settled, else the one the action names, else the oldest.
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
        .find(|f| f.held())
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
        return Err(refused("facts_changed"));
    };
    if item.aliases["fingerprint"] != facts::fingerprint(&found) {
        return Err(refused("facts_changed"));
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
    // Everything it was shown has been looked at, what it says nothing of included: an accepted answer is not bought twice.
    let left = facts::load(db, Some(&numbers)).await?;
    facts::checkpoint(db, &left.values().collect::<Vec<_>>()).await?;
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
    // As they stand now: a pin or a request made while the call was out counts.
    let explicit = sources.iter().filter(|f| f.held()).count();
    let barred = match action.operation {
        Operation::Contest | Operation::Synthesize | Operation::Recompose => explicit > 0,
        Operation::Merge | Operation::Resolve => explicit > 1,
        Operation::Keep => false,
    };
    if barred {
        return Err(refused("explicit_memory"));
    }
    if action.operation == Operation::Resolve && !sources.iter().all(|f| f.contested) {
        return Err(refused("not_contested"));
    }
    let kept = anchor(action, sources, all);
    let mut touched: BTreeSet<i64> = sources.iter().map(|f| f.number).collect();
    if action.operation == Operation::Keep {
        facts::checkpoint(db, sources).await?;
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
                retract(db, item, source).await?;
            }
            if !kept.explicit {
                clear(db, &kept.id).await?;
            }
        }
    }
    let changed = journal.close(db, item, &created).await?;
    touched.extend(&created);
    let now = facts::load(db, Some(&touched.into_iter().collect::<Vec<_>>())).await?;
    facts::checkpoint(db, &now.values().collect::<Vec<_>>()).await?;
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
async fn create(
    db: &mut SqliteConnection,
    item: &Item,
    new: New<'_>,
    proofs: &[evidence::Proof],
) -> Result<(String, i64)> {
    let said: Vec<i64> = proofs.iter().filter_map(|proof| proof.event).collect();
    let execution = basis(db, &item.id, &[], &said).await?;
    let id = new_id(db).await?;
    sqlx::query("INSERT INTO memory_facts(id,kind,person,space,visibility,visibility_entry,fact_key,created_execution,status,title) VALUES(?,?,?,?,?,?,?,?,'active',?)")
        .bind(&id).bind(new.kind).bind(new.person).bind(new.space).bind(new.visibility).bind(new.entry).bind(new.key)
        .bind(&execution).bind(new.title).execute(&mut *db).await?;
    sqlx::query(
        "INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES(?,1,?,0.9,?)",
    )
    .bind(&id)
    .bind(new.body)
    .bind(&execution)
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
        return Err(refused("episodes_changed"));
    }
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
        // Every message it names has to be one that was shown, and said by the person it is about.
        let mut cited = vec![];
        let mut known = !result.evidence.is_empty();
        for name in &result.evidence {
            let source = &item.aliases["events"][name];
            if source.is_null() || !(group || source["person"].as_str() == person) {
                known = false;
            } else if !cited.contains(&source) {
                cited.push(source);
            }
        }
        // The result is what was read of the newest episode it quotes, not of one that only came along.
        let quoted: Option<i64> = cited
            .iter()
            .filter_map(|source| source["episodes"].as_array())
            .flatten()
            .filter_map(Value::as_i64)
            .max();
        let read = live.iter().find(|(number, _, _)| Some(*number) == quoted);
        let supported = if known && !cited.is_empty() {
            proofs(db, &cited).await?
        } else {
            None
        };
        let (Some(proofs), Some((_, episode, revision))) = (supported, read) else {
            dropped += 1;
            continue;
        };
        let body = normalize(&result.content);
        let here = space.is_some() && (group || result.here_only());
        let kind = if group {
            "group"
        } else if here {
            "person_group"
        } else {
            "person"
        };
        let place = space.filter(|_| here);
        let target = match &result.updates {
            None => None,
            Some(name) => {
                let shown = &item.aliases["memories"][name];
                let fact = match shown["number"].as_i64() {
                    Some(number) => facts::load(db, Some(&[number])).await?.remove(&number),
                    None => None,
                };
                let fact = fact.filter(|f| {
                    // A correction stays where the memory was: the same kind, person and group.
                    shown["signature"] == f.signature.as_str()
                        && !f.fixed()
                        && f.kind == kind
                        && f.person.as_deref() == person
                        && f.space.as_deref() == place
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
            let said: Vec<i64> = proofs.iter().filter_map(|proof| proof.event).collect();
            let execution = basis(db, &item.id, &[&old.id], &said).await?;
            let text = Some(body.as_str());
            revise(db, &execution, &old.id, old.revision, text, Some(0.9)).await?;
            sqlx::query("INSERT INTO extract_fact_details(fact,kind,importance) VALUES(?,?,?) ON CONFLICT(fact) DO UPDATE SET importance=excluded.importance")
                .bind(&old.id).bind(&old.sort).bind(result.importance).execute(&mut *db).await?;
            for proof in proofs {
                evidence::attach(db, &old.id, proof).await?;
            }
            journal.close(db, item, &[]).await?;
            (old.id, old.number, old.revision + 1)
        } else {
            let repeated: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM memory_facts f JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision 
                 WHERE f.status='active' AND f.kind=? AND f.space IS ? AND f.person IS ? AND trim(v.body)=?)",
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
            let (id, number) = create(db, item, new, &proofs).await?;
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
            .bind(episode)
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
            return Err(refused("messages_changed"));
        };
        let ends = (&cited[0]["event"], &cited[cited.len() - 1]["event"]);
        let key = format!(
            "self_episode:{}",
            &scope::hash(&json!([entry, ends.0, ends.1, ordinal]))[..24]
        );
        let content = episode.content();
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
        let (id, number) = create(db, item, new, &proofs).await?;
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

/// A paid choice waits, apart from everybody's memory, until its run publishes. A run that fails publishes none.
async fn select(db: &mut SqliteConnection, item: &Item, reply: &Value) -> Result<Done> {
    let outcome = if item.kind == "profile" {
        let mut responses = vec![];
        if !item.aliases["first"].is_null() {
            responses.push(item.aliases["first"].clone());
        }
        responses.push(reply.clone());
        json!({"profiles":[{"person_id":item.aliases["person_id"],"audience":item.aliases["audience"],"base_version":item.aliases["base_version"],
            "signature":item.aliases["signature"],"unshown":item.aliases["unshown"],"profile":null,"responses":responses}]})
    } else {
        let names = output::selected(reply)?;
        let distinct: BTreeSet<&String> = names.iter().collect();
        if distinct.len() != names.len() || names.len() > 10 {
            return Err(refused("duplicate_or_too_many"));
        }
        // Those nobody was asked about keep their places first.
        let mut chosen: Vec<i64> = serde_json::from_value(item.aliases["stays"].clone())?;
        for name in &names {
            let number = item.aliases["facts"][name].as_i64();
            chosen.push(number.ok_or_else(|| refused("unknown_alias"))?);
        }
        if let Some(room) = item.aliases["room"].as_u64() {
            chosen.truncate(usize::try_from(room)?);
        }
        if item.kind == "resident" {
            let space = item.aliases["space"].as_str().ok_or("group")?;
            json!({"resident":{space:{"offered":item.aliases["offered"],"selected":chosen}}})
        } else {
            let owner = item.aliases["owner"].as_str().ok_or("audience")?;
            json!({"episodes":{owner:{"offered":item.aliases["offered"],"selected":chosen,"reason":"dream"}}})
        }
    };
    if item.kind == "profile"
        && let Some(code) = publish::rehearse(db, &item.zone, &outcome).await?
    {
        if code == "schema_validation" && item.attempt == 1 {
            return Err(Invalid("schema_validation").into());
        }
        return Ok(("failed", Some(code)));
    }
    sqlx::query("UPDATE memory_upkeep_items SET held=? WHERE id=?")
        .bind(json!({"used":item.aliases["used"],"said":item.aliases["said"],"replies":item.aliases["replies"],"reference":item.aliases["reference"],"outcome":outcome}).to_string())
        .bind(&item.id)
        .execute(db)
        .await?;
    Ok(APPLIED)
}

// ------------------------------------------------------------------ rollback

/// Undo one applied operation, unless a fact it touched has changed since or somebody has pinned one since. The facts it
/// created are retracted; the ones it replaced come back with the text and the sources they had, and to the place a Dream
/// had given them, all of them or none. An episode that was read stays read. `moved` holds, for
/// each fact this rollback itself has put back, the revision it had then and the one it has now.
pub(super) async fn rollback(
    db: &mut SqliteConnection,
    operation: i64,
    moved: &mut BTreeMap<i64, (i64, i64)>,
) -> Result<Value> {
    let before = moved.clone();
    sqlx::query("SAVEPOINT upkeep_undo")
        .execute(&mut *db)
        .await?;
    let done = take_back(db, operation, moved).await;
    let whole = done.as_ref().is_ok_and(|done| done["rolled_back"] == true);
    if !whole {
        *moved = before;
        sqlx::query("ROLLBACK TO upkeep_undo")
            .execute(&mut *db)
            .await?;
    }
    sqlx::query("RELEASE upkeep_undo").execute(&mut *db).await?;
    done
}
async fn take_back(
    db: &mut SqliteConnection,
    operation: i64,
    moved: &mut BTreeMap<i64, (i64, i64)>,
) -> Result<Value> {
    let row = sqlx::query(
        "SELECT o.item,o.ordinal,o.kind,o.before,o.after,o.evidence,o.choices,o.pins,o.rolled_back_at,i.execution,r.zone FROM memory_upkeep_operations o
         JOIN memory_upkeep_items i ON i.id=o.item JOIN memory_upkeep_runs r ON r.id=i.run WHERE o.id=?",
    )
    .bind(operation)
    .fetch_one(&mut *db)
    .await?;
    let answer = |done: bool, reason: Option<&str>| json!({"operation":operation,"rolled_back":done,"reason":reason});
    if row.try_get::<Option<&str>, _>("rolled_back_at")?.is_some() {
        return Ok(answer(false, Some("already_rolled_back")));
    }
    let execution: String = row.try_get("execution")?;
    let item: String = row.try_get("item")?;
    let key = format!("{item}:{}", row.try_get::<i64, _>("ordinal")?);
    let rewrote = row.try_get::<&str, _>("kind")? == "correct";
    let before: Vec<Value> = serde_json::from_str(row.try_get("before")?)?;
    let after: Vec<Value> = serde_json::from_str(row.try_get("after")?)?;
    let touched: BTreeSet<i64> = after.iter().filter_map(|s| s["fact"].as_i64()).collect();
    let mut standing = snapshot(db, &touched).await?;
    let mut revisions = BTreeMap::new();
    for state in standing.as_array_mut().into_iter().flatten() {
        let number = state["fact"].as_i64().ok_or("recorded fact")?;
        let revision = state["revision"].as_i64().ok_or("recorded revision")?;
        revisions.insert(number, revision);
        if let Some((then, now)) = moved.get(&number)
            && *now == revision
        {
            state["revision"] = json!(then);
        }
    }
    if standing != json!(after) {
        return Ok(answer(false, Some("changed_since")));
    }
    let pinned: BTreeSet<String> = serde_json::from_str(row.try_get("pins")?)?;
    if !layers::pins(db, &numbers(&touched))
        .await?
        .is_subset(&pinned)
    {
        return Ok(answer(false, Some("changed_since")));
    }
    for old in &before {
        let now = after.iter().find(|now| now["fact"] == old["fact"]);
        if now.is_some_and(|now| now["revision"] != old["revision"]) {
            let kept: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM memory_versions v JOIN memory_facts f ON f.id=v.fact WHERE f.number=? AND v.revision=? AND v.body IS NOT NULL)",
            )
            .bind(old["fact"].as_i64())
            .bind(old["revision"].as_i64())
            .fetch_one(&mut *db)
            .await?;
            if !kept {
                return Ok(answer(false, Some("earlier_text_unavailable")));
            }
        }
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
        let revision = revisions[&number];
        let id: String = sqlx::query_scalar("SELECT id FROM memory_facts WHERE number=?")
            .bind(number)
            .fetch_one(&mut *db)
            .await?;
        let Some(old) = before.iter().find(|s| s["fact"] == number) else {
            let rests = basis(db, &item, &[&id], &[]).await?;
            revise(db, &rests, &id, revision, None, None).await?;
            clear(db, &id).await?;
            receipt(db, &execution, &format!("{key}:undo"), number, "rollback").await?;
            continue;
        };
        if old["revision"] != now["revision"] {
            let then = old["revision"].as_i64().ok_or("recorded revision")?;
            let (body, confidence): (Option<String>, Option<f64>) = sqlx::query_as(
                "SELECT body,confidence FROM memory_versions WHERE fact=? AND revision=?",
            )
            .bind(&id)
            .bind(then)
            .fetch_one(&mut *db)
            .await?;
            let body = body.ok_or_else(|| refused("earlier_text_unavailable"))?;
            let rests = basis(db, &item, &[], &[]).await?;
            // Every version since rests on the undo alone: a message only what is taken back was made of takes nothing of
            // the fact with it any more. The text of a correction goes with those messages.
            sqlx::query("UPDATE memory_versions SET body=CASE WHEN ?1 THEN NULL ELSE body END,execution=?2 WHERE fact=?3 AND revision>?4 AND revision<=?5")
                .bind(rewrote).bind(&rests).bind(&id).bind(then).bind(revision).execute(&mut *db).await?;
            depend(db, &rests, &id).await?;
            revise(db, &rests, &id, revision, Some(&body), confidence).await?;
            moved.insert(number, (then, revision + 1));
            if rewrote {
                profiles::uncorrected(db, number, then, revision).await?;
            }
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
    let restored: BTreeSet<i64> = before.iter().filter_map(|s| s["fact"].as_i64()).collect();
    let created: Vec<i64> = touched.difference(&restored).copied().collect();
    let choices: Value = serde_json::from_str(row.try_get("choices")?)?;
    let hindered = layers::put_back(
        db,
        row.try_get("zone")?,
        &choices,
        &numbers(&restored),
        &created,
    )
    .await?;
    if hindered.is_some() {
        return Ok(answer(false, hindered));
    }
    sqlx::query("UPDATE memory_upkeep_operations SET rolled_back_at=CURRENT_TIMESTAMP WHERE id=?")
        .bind(operation)
        .execute(&mut *db)
        .await?;
    // The next night looks at them again only when something else changes.
    let restored = facts::load(db, Some(&touched.into_iter().collect::<Vec<_>>())).await?;
    facts::checkpoint(db, &restored.values().collect::<Vec<_>>()).await?;
    Ok(answer(true, None))
}
