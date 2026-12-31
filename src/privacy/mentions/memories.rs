//! Other people's memories of a cleaned message. A fact that rests on one, or that a reader of one wrote, loses the
//! person's names and numbers in every revision and every field, whoever held a number later: what a number meant
//! in it is not asked, as upstream does not ask it of a message.
use super::text::{Names, clean, redact_json};
use crate::{Result, memory::embedding::profile};
use serde_json::Value;
use sqlx::SqliteConnection;
use std::collections::{BTreeMap, BTreeSet};

/// Where a forget meets the memories, and what it takes out of them.
pub(super) struct Reach<'a> {
    /// Every message this forget has cleaned, now or before, as a JSON list.
    pub(super) messages: String,
    /// Executions an earlier run of this forget recorded.
    pub(super) recorded: BTreeSet<String>,
    /// Whether this forget has cleaned messages before. A profile made since then goes only for a reason of its own.
    pub(super) again: bool,
    pub(super) names: &'a Names,
}

/// The facts of these messages and readers, each with whether one of them is evidence of it.
async fn supported(
    db: &mut SqliteConnection,
    reach: &Reach<'_>,
    shown: &BTreeSet<String>,
) -> Result<BTreeMap<String, bool>> {
    let readers: BTreeSet<&String> = reach.recorded.iter().chain(shown).collect();
    let rows: Vec<(String, bool)> = sqlx::query_as(
        "SELECT fact,max(evidence) FROM (
           SELECT fact,0 AS evidence FROM memory_versions WHERE execution IN(SELECT value FROM json_each(?2))
           UNION SELECT fact,1 FROM memory_evidence WHERE event IN(SELECT value FROM json_each(?1))
           UNION SELECT fact,1 FROM memory_evidence WHERE origin_execution IN(SELECT value FROM json_each(?2))
         ) GROUP BY fact",
    )
    .bind(&reach.messages)
    .bind(serde_json::to_string(&readers)?)
    .fetch_all(db)
    .await?;
    Ok(rows.into_iter().collect())
}

/// Every text a fact keeps: its table, the column that holds the fact's id, the revision a row is of, the text.
/// Triggers carry the current key and category to the metadata of the current revision.
const TEXTS: [(&str, &str, &str, &str); 7] = [
    ("memory_facts", "id", "NULL", "title"),
    ("memory_facts", "id", "NULL", "prompt_before_title"),
    ("memory_facts", "id", "NULL", "fact_key"),
    ("extract_fact_details", "fact", "NULL", "category"),
    ("memory_versions", "fact", "revision", "body"),
    ("fact_metadata_versions", "fact", "revision", "memory_key"),
    ("fact_metadata_versions", "fact", "revision", "category"),
];

/// What the search index and a vector are made from: kind, category, key and body.
async fn document(db: &mut SqliteConnection, fact: &str) -> Result<[String; 4]> {
    let (kind, category, key, body): (String, String, String, String) = sqlx::query_as(
        "SELECT coalesce(d.kind,'fact'),coalesce(d.category,''),f.fact_key,coalesce(v.body,'') FROM memory_facts f
         LEFT JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
         LEFT JOIN extract_fact_details d ON d.fact=f.id WHERE f.id=?",
    )
    .bind(fact)
    .fetch_one(db)
    .await?;
    Ok([kind, category, key, body])
}

/// Take the names out of a fact, and drop what was computed from the old words so that it is made again. Returns
/// the revisions that changed; none means the fact's own fields, which every reader of it saw.
async fn clean_fact(
    db: &mut SqliteConnection,
    fact: &str,
    names: &Names,
) -> Result<BTreeSet<Option<i64>>> {
    let before = document(db, fact).await?;
    let mut changed = BTreeSet::new();
    for (table, owner, revision, column) in TEXTS {
        let rows: Vec<(i64, Option<i64>, String)> = sqlx::query_as(&format!(
            "SELECT rowid,{revision},{column} FROM {table} WHERE {owner}=? AND {column} IS NOT NULL"
        ))
        .bind(fact)
        .fetch_all(&mut *db)
        .await?;
        for (row, revision, text) in rows {
            let kept = clean(&text, names);
            if kept == text {
                continue;
            }
            sqlx::query(&format!("UPDATE {table} SET {column}=? WHERE rowid=?"))
                .bind(kept)
                .bind(row)
                .execute(&mut *db)
                .await?;
            changed.insert(revision);
        }
    }
    let after = document(db, fact).await?;
    if before != after {
        for statement in [
            "DELETE FROM memory_retrieval_fts WHERE rowid=(SELECT number FROM memory_facts WHERE id=?)",
            "INSERT INTO memory_retrieval_fts(rowid,content,memory_key,category)
              SELECT number,content,fact_key,category FROM retrieval_documents WHERE id=?",
        ] {
            sqlx::query(statement).bind(fact).execute(&mut *db).await?;
        }
        drop_vectors(
            db,
            fact,
            before.each_ref().map(String::as_str),
            after.each_ref().map(String::as_str),
        )
        .await?;
    }
    Ok(changed)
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

/// Whoever read these revisions, a vector request included, and what they started.
async fn readers(db: &mut SqliteConnection, read: &[(String, Option<i64>)]) -> Result<Vec<String>> {
    Ok(sqlx::query_scalar(
        "WITH RECURSIVE changed(fact,revision) AS (
           SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?1)
         ), reader(execution) AS (
           SELECT r.execution FROM memory_reads r JOIN changed c ON c.fact=r.fact
             AND (c.revision IS NULL OR c.revision=r.revision)
           UNION SELECT r.execution FROM embedding_items i JOIN embedding_requests r ON r.logical=i.logical
             JOIN changed c ON c.fact=i.fact AND (c.revision IS NULL OR c.revision=i.revision)
           UNION SELECT child.id FROM reader r JOIN main_origins o ON o.parent=r.execution
             JOIN executions child ON child.origin=o.ref
         ) SELECT execution FROM reader",
    )
    .bind(serde_json::to_string(read)?)
    .fetch_all(db)
    .await?)
}

/// A profile written from an affected fact goes whole, with its versions, as upstream deletes it.
async fn drop_profiles(
    db: &mut SqliteConnection,
    affected: &BTreeSet<String>,
    facts: &BTreeSet<String>,
    names: &Names,
) -> Result<()> {
    const OWNERS: &str = "SELECT p.id FROM memory_facts f JOIN persons p ON p.id=f.person
       WHERE f.id IN(SELECT value FROM json_each(?1))
      UNION SELECT p.current_root FROM memory_facts f JOIN persons p ON p.id=f.person
       WHERE f.id IN(SELECT value FROM json_each(?1))";
    // One taken over from Python Yuki can still say what the facts behind it no longer do.
    let written: Vec<(String, String)> = sqlx::query_as(&format!(
        "SELECT person,json_array(json(entries),json(topics),reason) FROM memory_profile_versions WHERE person IN({OWNERS})"
    ))
    .bind(serde_json::to_string(facts)?)
    .fetch_all(&mut *db)
    .await?;
    let mut people = BTreeSet::new();
    for (person, raw) in written {
        let before: Value = serde_json::from_str(&raw)?;
        let mut after = before.clone();
        redact_json(&mut after, names);
        if after != before {
            people.insert(person);
        }
    }
    let (affected, people) = (
        serde_json::to_string(affected)?,
        serde_json::to_string(&people)?,
    );
    for table in ["memory_profile_versions", "memory_profiles"] {
        sqlx::query(&format!(
            "DELETE FROM {table} WHERE person IN({OWNERS} UNION SELECT value FROM json_each(?2))"
        ))
        .bind(&affected)
        .bind(&people)
        .execute(&mut *db)
        .await?;
    }
    Ok(())
}

/// `shown` gains whoever read a changed fact, and what those wrote is cleaned in turn. Each fact is cleaned once,
/// so this ends when no further fact is found.
pub(super) async fn scrub_memories(
    db: &mut SqliteConnection,
    reach: &Reach<'_>,
    shown: &mut BTreeSet<String>,
) -> Result<()> {
    let (mut done, mut affected) = (BTreeSet::new(), BTreeSet::new());
    loop {
        let mut read: Vec<(String, Option<i64>)> = Vec::new();
        for (fact, evidence) in supported(db, reach, shown).await? {
            if evidence && !reach.again {
                affected.insert(fact.clone());
            }
            if !done.insert(fact.clone()) {
                continue;
            }
            let changed = clean_fact(db, &fact, reach.names).await?;
            if !changed.is_empty() {
                affected.insert(fact.clone());
            }
            read.extend(changed.into_iter().map(|revision| (fact.clone(), revision)));
        }
        if read.is_empty() {
            break;
        }
        shown.extend(readers(db, &read).await?);
    }
    drop_profiles(db, &affected, &done, reach.names).await
}
