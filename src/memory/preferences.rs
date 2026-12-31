//! A person's interaction preferences. As in Yuki 4.2.1 each is an explicit memory fact of the person whose
//! kind is `preference`, so versions, recall, merging and forgetting are those of every other fact.
use super::{
    facts::{self, Edit, Subject},
    metadata::{self, Patch},
    scope::Reader,
    tools::{Evidence, commit, original_event},
};
use crate::{Result, tools::contract::Refusal};
use sqlx::SqliteConnection;

/// The turn that asks, and the operation its write is recorded under.
pub(crate) struct Call<'a> {
    pub exec: &'a str,
    pub actor: &'a str,
    pub op: &'a str,
    /// Whose preferences, as the person is known now.
    pub target: &'a str,
}

/// Each preference of a person by key, the oldest first.
pub(crate) async fn list(
    conn: &mut SqliteConnection,
    target: &str,
) -> Result<Vec<(String, String)>> {
    Ok(rows(conn, target)
        .await?
        .into_iter()
        .map(|(_, key, value)| (key, value))
        .collect())
}

async fn rows(conn: &mut SqliteConnection, target: &str) -> Result<Vec<(String, String, String)>> {
    Ok(sqlx::query_as(
        "SELECT f.id,f.fact_key,v.body FROM memory_facts f JOIN extract_fact_details d ON d.fact=f.id AND d.kind='preference'
         JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision JOIN persons p ON p.id=f.person
         WHERE f.kind='person' AND f.status='active' AND v.body IS NOT NULL AND coalesce(p.current_root,p.id)=?
          AND (d.valid_until IS NULL OR julianday(d.valid_until)>julianday('now')) ORDER BY f.number",
    )
    .bind(target)
    .fetch_all(conn)
    .await?)
}

/// The fact a key names, and what the caller read of it. Two facts under one key are never guessed between.
async fn current(
    conn: &mut SqliteConnection,
    r: &Reader,
    target: &str,
    key: &str,
) -> Result<Option<(String, i64, String)>> {
    let mut found = rows(conn, target)
        .await?
        .into_iter()
        .filter(|(_, have, _)| have == key);
    let Some((fact, _, _)) = found.next() else {
        return Ok(None);
    };
    if found.next().is_some() {
        return Err(Refusal::new(
            "not_done",
            "同一偏好键存在多条记忆，请按事实 ID 指定要修改的记录",
        )
        .into());
    }
    let read = facts::read(conn, r, Some(&fact), "", 1, false, false).await?;
    let row = &read["items"][0];
    let revision = row["revision"].as_i64().ok_or("fact unavailable")?;
    let proof = row["proof"].as_str().ok_or("fact unavailable")?.to_owned();
    Ok(Some((fact, revision, proof)))
}

/// The caller's own view, or for another person an administrator's view of that person.
async fn reader(conn: &mut SqliteConnection, call: &Call<'_>) -> Result<(Reader, String)> {
    let own = Reader::at(conn, call.exec, call.actor, false, true).await?;
    if own.root == call.target {
        let person = own.base.subject.clone();
        return Ok((own, person));
    }
    let mut r = Reader::at(conn, call.exec, call.actor, true, true).await?;
    r.root = call.target.to_owned();
    Ok((r, call.target.to_owned()))
}

/// Store a value, as a new fact or as a correction of the one that has this key.
pub(crate) async fn set(
    conn: &mut SqliteConnection,
    call: &Call<'_>,
    key: &str,
    value: &str,
) -> Result<()> {
    let (key, value) = (metadata::normalize(key), metadata::normalize(value));
    if key.is_empty() || value.is_empty() {
        return Err(Refusal::new("not_done", "偏好键和值不能为空").into());
    }
    let (r, person) = reader(conn, call).await?;
    let evidence = vec![original_event(conn, call.exec, call.op, &Evidence::default()).await?];
    let metadata = Some(Patch {
        memory_key: Some(key.clone()),
        category: Some("preference".into()),
        kind: Some("preference".into()),
        importance: Some(4),
        ..Default::default()
    });
    let edit = match current(conn, &r, call.target, &key).await? {
        Some((fact, revision, proof)) => Edit::Correct {
            fact,
            revision,
            proof,
            body: value,
            confidence: Some(1.0),
            evidence,
            metadata,
        },
        None => Edit::Add {
            subject: Subject {
                kind: "person".into(),
                person: Some(person),
                space: None,
                visibility: None,
                entry: None,
            },
            fact_key: key,
            body: value,
            confidence: Some(1.0),
            evidence,
            metadata,
        },
    };
    commit(conn, &r, call.exec, call.op, &edit, true).await?;
    Ok(())
}

/// Retract a preference. Says whether there was one.
pub(crate) async fn delete(
    conn: &mut SqliteConnection,
    call: &Call<'_>,
    key: &str,
) -> Result<bool> {
    let (r, _) = reader(conn, call).await?;
    let Some((fact, revision, proof)) =
        current(conn, &r, call.target, &metadata::normalize(key)).await?
    else {
        return Ok(false);
    };
    let edit = Edit::Retract {
        fact,
        revision,
        proof,
    };
    commit(conn, &r, call.exec, call.op, &edit, false).await?;
    Ok(true)
}
