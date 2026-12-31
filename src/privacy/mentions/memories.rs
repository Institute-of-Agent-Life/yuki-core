//! Other people's memories of a cleaned message. A fact is written again and again, and a number in it is the one
//! the last message behind that writing gave it, so each revision is cleaned by its own names.
use super::derived::json_keys;
use super::holders::Held;
use super::text::{Names, clean, find};
use crate::{Result, memory::embedding::profile};
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, BTreeSet};

/// What one source of a fact says about the numbers in it, from the first revision written with it.
#[derive(Default)]
struct Source {
    revision: i64,
    theirs: Names,
    /// Held by somebody else when that source was sent.
    others: Names,
}

/// The sources of one fact, and whether a cleaned message or its reader is evidence of it.
#[derive(Default)]
struct Basis {
    sources: Vec<Source>,
    evidenced: bool,
}
impl Basis {
    /// The names to take out of one revision: a number is whose the last source before it says it is, and one
    /// two people share there stays, as a number that may be somebody else's does upstream.
    fn at(&self, revision: i64) -> Names {
        self.sources
            .iter()
            .flat_map(|source| &source.theirs)
            .filter(|name| {
                let giving: Vec<&Source> = self
                    .sources
                    .iter()
                    .filter(|s| s.theirs.contains(*name) || s.others.contains(*name))
                    .collect();
                let revisions = || giving.iter().map(|s| s.revision);
                let last = revisions()
                    .filter(|r| *r <= revision)
                    .max()
                    .or_else(|| revisions().min());
                giving
                    .iter()
                    .filter(|s| Some(s.revision) == last)
                    .all(|s| !s.others.contains(*name))
            })
            .cloned()
            .collect()
    }
}

/// The facts that rest on these messages or on what their readers were told, or that such a reader wrote.
async fn supported(
    db: &mut SqliteConnection,
    events: &BTreeMap<i64, Names>,
    shown: &BTreeMap<String, Names>,
    others: &[Held],
) -> Result<BTreeMap<String, Basis>> {
    let (messages, readers) = (json_keys(events)?, json_keys(shown)?);
    let written: Vec<(String, i64, String)> = sqlx::query_as(
        "SELECT fact,revision,execution FROM memory_versions WHERE execution IN(SELECT value FROM json_each(?1))
         AND body IS NOT NULL",
    )
    .bind(&readers)
    .fetch_all(&mut *db)
    .await?;
    let evidenced: Vec<String> = sqlx::query_scalar(
        "SELECT DISTINCT fact FROM memory_evidence WHERE event IN(SELECT value FROM json_each(?1))
         OR origin_execution IN(SELECT value FROM json_each(?2))",
    )
    .bind(&messages)
    .bind(&readers)
    .fetch_all(&mut *db)
    .await?;
    let mut found: BTreeMap<String, Basis> = BTreeMap::new();
    for fact in evidenced {
        found.entry(fact).or_default().evidenced = true;
    }
    for (fact, revision, execution) in written {
        found.entry(fact).or_default().sources.push(Source {
            revision,
            theirs: shown[&execution].clone(),
            others: Names::new(),
        });
    }
    // A message counts from the first revision whose writer read it.
    let rows: Vec<(String, Option<i64>, Option<String>, i64)> = sqlx::query_as(
        "SELECT v.fact,v.event,v.origin_execution,coalesce((SELECT min(n.revision) FROM memory_versions n
           JOIN executions x ON x.id=n.execution WHERE n.fact=v.fact AND (n.execution=v.origin_execution OR x.source=v.event
            OR EXISTS(SELECT 1 FROM main_dependencies d WHERE d.execution=x.id AND d.event=v.event)
            OR EXISTS(SELECT 1 FROM main_inputs i WHERE i.execution=x.id AND i.event=v.event))),1)
         FROM memory_evidence v WHERE v.fact IN(SELECT value FROM json_each(?)) ORDER BY v.id",
    )
    .bind(json_keys(&found)?)
    .fetch_all(&mut *db)
    .await?;
    for (fact, event, execution, revision) in rows {
        let theirs = event
            .and_then(|id| events.get(&id))
            .or_else(|| execution.and_then(|id| shown.get(&id)));
        let source = match (theirs, event) {
            (Some(theirs), _) => Source {
                revision,
                theirs: theirs.clone(),
                others: Names::new(),
            },
            (None, Some(event)) => Source {
                revision,
                theirs: Names::new(),
                others: named_others(db, event, others).await?,
            },
            (None, None) => continue,
        };
        if let Some(basis) = found.get_mut(&fact) {
            basis.sources.push(source);
        }
    }
    Ok(found)
}

/// The numbers in a message that somebody else held when it was sent.
async fn named_others(db: &mut SqliteConnection, event: i64, others: &[Held]) -> Result<Names> {
    let (envelope, at, platform, namespace): (String, i64, String, String) = sqlx::query_as(
        "SELECT e.envelope,CASE WHEN e.occurred_at<=e.observed_at THEN e.occurred_at ELSE e.observed_at END,
           a.platform,a.namespace FROM events e JOIN accounts a ON a.id=e.account_id WHERE e.id=?",
    )
    .bind(event)
    .fetch_one(db)
    .await?;
    let mut names: Names = others
        .iter()
        .filter(|other| other.at(&platform, &namespace, Some(at)))
        .map(|other| other.native.clone())
        .collect();
    names.retain(|name| !find(&envelope, &Names::from([name.clone()])).is_empty());
    Ok(names)
}

/// What a cleaned fact no longer says, and in which revisions; none of them means the fact's own fields, which
/// every reader of it saw.
#[derive(Default)]
struct Changed {
    names: Names,
    revisions: BTreeSet<Option<i64>>,
}

/// One text cleaned by the names of its revision, if that changes it.
fn cleaned(text: Option<&str>, names: &Names) -> Option<String> {
    let text = text?;
    let kept = clean(text, names);
    (kept != text).then_some(kept)
}

/// Take the names out of a fact's own words. What was computed from the old words is dropped and made again.
async fn clean_fact(
    db: &mut SqliteConnection,
    fact: &str,
    basis: &Basis,
) -> Result<Option<Changed>> {
    type Fields = (
        i64,
        String,
        Option<String>,
        Option<String>,
        String,
        Option<String>,
    );
    let (revision, key, title, published, kind, category): Fields = sqlx::query_as(
        "SELECT f.revision,f.fact_key,f.title,f.prompt_before_title,coalesce(d.kind,'fact'),d.category
         FROM memory_facts f LEFT JOIN extract_fact_details d ON d.fact=f.id WHERE f.id=?",
    )
    .bind(fact)
    .fetch_one(&mut *db)
    .await?;
    let mut changed = Changed::default();
    let current = basis.at(revision);
    for (column, text) in [("title", &title), ("prompt_before_title", &published)] {
        if let Some(kept) = cleaned(text.as_deref(), &current) {
            sqlx::query(&format!("UPDATE memory_facts SET {column}=? WHERE id=?"))
                .bind(kept)
                .bind(fact)
                .execute(&mut *db)
                .await?;
            changed.revisions.insert(None);
        }
    }
    // Triggers carry the current key and category to the search index.
    let new_key = cleaned(Some(&key), &current);
    if let Some(kept) = &new_key {
        sqlx::query("UPDATE memory_facts SET fact_key=? WHERE id=?")
            .bind(kept)
            .bind(fact)
            .execute(&mut *db)
            .await?;
        changed.revisions.insert(None);
    }
    let new_category = cleaned(category.as_deref(), &current);
    if let Some(kept) = &new_category {
        sqlx::query("UPDATE extract_fact_details SET category=? WHERE fact=?")
            .bind(kept)
            .bind(fact)
            .execute(&mut *db)
            .await?;
        changed.revisions.insert(None);
    }
    let versions: Vec<(i64, Option<String>, Option<String>, Option<String>)> = sqlx::query_as(
        "SELECT v.revision,v.body,m.memory_key,m.category FROM memory_versions v
         LEFT JOIN fact_metadata_versions m ON m.fact=v.fact AND m.revision=v.revision WHERE v.fact=?",
    )
    .bind(fact)
    .fetch_all(&mut *db)
    .await?;
    let (mut body, mut new_body) = (String::new(), None);
    for (at, text, old_key, old_category) in versions {
        let names = basis.at(at);
        let kept = cleaned(text.as_deref(), &names);
        for (statement, kept) in [
            (
                "UPDATE memory_versions SET body=? WHERE fact=? AND revision=?",
                &kept,
            ),
            (
                "UPDATE fact_metadata_versions SET memory_key=? WHERE fact=? AND revision=?",
                &cleaned(old_key.as_deref(), &names),
            ),
            (
                "UPDATE fact_metadata_versions SET category=? WHERE fact=? AND revision=?",
                &cleaned(old_category.as_deref(), &names),
            ),
        ] {
            if let Some(kept) = kept {
                sqlx::query(statement)
                    .bind(kept)
                    .bind(fact)
                    .bind(at)
                    .execute(&mut *db)
                    .await?;
                changed.revisions.insert(Some(at));
                changed.names.extend(names.iter().cloned());
            }
        }
        if at == revision {
            (body, new_body) = (text.unwrap_or_default(), kept);
        }
    }
    if changed.revisions.is_empty() {
        return Ok(None);
    }
    changed.names.extend(current);
    if new_body.is_some() {
        for statement in [
            "DELETE FROM memory_retrieval_fts WHERE rowid=(SELECT number FROM memory_facts WHERE id=?)",
            "INSERT INTO memory_retrieval_fts(rowid,content,memory_key,category)
              SELECT number,content,fact_key,category FROM retrieval_documents WHERE id=?",
        ] {
            sqlx::query(statement).bind(fact).execute(&mut *db).await?;
        }
    }
    let category = category.unwrap_or_default();
    let before = [
        kind.as_str(),
        category.as_str(),
        key.as_str(),
        body.as_str(),
    ];
    let after = [
        kind.as_str(),
        new_category.as_deref().unwrap_or(&category),
        new_key.as_deref().unwrap_or(&key),
        new_body.as_deref().unwrap_or(&body),
    ];
    drop_vectors(db, fact, before, after).await?;
    Ok(Some(changed))
}

/// A vector goes only when the text sent for it did change. One paid for, or that may have been, is not asked
/// for again while its text is the same.
async fn drop_vectors(
    db: &mut SqliteConnection,
    fact: &str,
    before: [&str; 4],
    after: [&str; 4],
) -> Result<()> {
    let hashes: Vec<String> = sqlx::query_scalar(
        "SELECT content_hash FROM fact_vectors WHERE fact=?1 UNION
         SELECT content_hash FROM embedding_items WHERE fact=?1 AND state NOT IN('released','stale')",
    )
    .bind(fact)
    .fetch_all(&mut *db)
    .await?;
    for hash in hashes {
        if profile::unchanged(before, after, &hash) {
            continue;
        }
        for statement in [
            "DELETE FROM fact_vectors WHERE fact=? AND content_hash=?",
            "UPDATE embedding_items SET state='stale' WHERE fact=? AND content_hash=? AND state!='released'",
        ] {
            sqlx::query(statement)
                .bind(fact)
                .bind(&hash)
                .execute(&mut *db)
                .await?;
        }
    }
    Ok(())
}

/// A profile written from an affected fact goes whole, with its versions, as upstream deletes it, and the facts
/// lose the names. `shown` gains whoever read those facts, a vector request included.
pub(super) async fn scrub_memories(
    db: &mut SqliteConnection,
    events: &BTreeMap<i64, Names>,
    shown: &mut BTreeMap<String, Names>,
    others: &[Held],
) -> Result<()> {
    loop {
        let mut changed = BTreeMap::new();
        let mut profiled = BTreeSet::new();
        for (fact, basis) in supported(db, events, shown, others).await? {
            let change = clean_fact(db, &fact, &basis).await?;
            if basis.evidenced || change.is_some() {
                profiled.insert(fact.clone());
            }
            if let Some(change) = change {
                changed.insert(fact, change);
            }
        }
        for table in ["memory_profile_versions", "memory_profiles"] {
            sqlx::query(&format!(
                "DELETE FROM {table} WHERE person IN(
                  SELECT p.id FROM memory_facts f JOIN persons p ON p.id=f.person WHERE f.id IN(SELECT value FROM json_each(?1))
                  UNION SELECT p.current_root FROM memory_facts f JOIN persons p ON p.id=f.person
                   WHERE f.id IN(SELECT value FROM json_each(?1)))"
            ))
            .bind(serde_json::to_string(&profiled)?)
            .execute(&mut *db)
            .await?;
        }
        if changed.is_empty() {
            return Ok(());
        }
        let read: Vec<(&String, &Option<i64>)> = changed
            .iter()
            .flat_map(|(fact, change)| change.revisions.iter().map(move |r| (fact, r)))
            .collect();
        let rows: Vec<(String, String)> = sqlx::query_as(
            "WITH RECURSIVE changed(fact,revision) AS (
               SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?1)
             ), reader(execution,fact) AS (
               SELECT r.execution,r.fact FROM memory_reads r JOIN changed c ON c.fact=r.fact
                 AND (c.revision IS NULL OR c.revision=r.revision)
               UNION SELECT r.execution,i.fact FROM embedding_items i JOIN embedding_requests r ON r.logical=i.logical
                 JOIN changed c ON c.fact=i.fact AND (c.revision IS NULL OR c.revision=i.revision)
               UNION SELECT child.id,r.fact FROM reader r JOIN main_origins o ON o.parent=r.execution
                 JOIN executions child ON child.origin=o.ref
             ) SELECT execution,fact FROM reader",
        )
        .bind(serde_json::to_string(&read)?)
        .fetch_all(&mut *db)
        .await?;
        for (execution, fact) in rows {
            shown
                .entry(execution)
                .or_default()
                .extend(changed[&fact].names.iter().cloned());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn each_revision_is_cleaned_by_whose_number_its_last_source_gave() {
        let names = |on: bool| {
            if on {
                Names::from(["1001".to_owned()])
            } else {
                Names::new()
            }
        };
        let basis = |sources: &[(i64, bool, bool)]| Basis {
            sources: sources
                .iter()
                .map(|(revision, theirs, others)| Source {
                    revision: *revision,
                    theirs: names(*theirs),
                    others: names(*others),
                })
                .collect(),
            evidenced: true,
        };
        let cleaned = |b: &Basis| [1, 2, 3].map(|revision| !b.at(revision).is_empty());
        // Bob's number first, then the message of its next holder.
        assert_eq!(
            cleaned(&basis(&[(1, true, false), (2, false, true)])),
            [true, false, false]
        );
        // A later message that does not name it leaves it Bob's.
        assert_eq!(
            cleaned(&basis(&[(1, true, false), (2, false, false)])),
            [true, true, true]
        );
        assert_eq!(
            cleaned(&basis(&[(1, false, true), (2, true, false)])),
            [false, true, true]
        );
        // Both at once: it may be the other's.
        assert_eq!(
            cleaned(&basis(&[(2, true, false), (2, false, true)])),
            [false, false, false]
        );
        assert_eq!(cleaned(&basis(&[(2, true, false)])), [true, true, true]);
    }
}
