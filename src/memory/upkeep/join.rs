//! Two memories an administrator joins, and a contradiction they settle. Evidence and history stay, and nothing goes
//! from one person, place or audience to another.
use super::apply::{clear, copy_evidence, depend, revise};
use crate::{
    Result,
    memory::{
        facts::Subject,
        scope::{hash, same_subject},
    },
    refused, settings,
};
use serde_json::json;
use sqlx::{Row, SqliteConnection};

struct Known {
    id: String,
    number: i64,
    revision: i64,
    status: String,
    contested: bool,
    /// A disputed alternative is out of recall until it is chosen.
    aside: bool,
    subject: Subject,
}
impl Known {
    fn standing(&self) -> bool {
        self.status == "active" || self.status == "contested"
    }
}
async fn known(db: &mut SqliteConnection, number: i64) -> Result<Option<Known>> {
    let row = sqlx::query(
        "SELECT f.*,s.status AS standing,s.conflict_state FROM memory_facts f JOIN memory_fact_states s ON s.id=f.id WHERE f.number=?",
    )
    .bind(number)
    .fetch_optional(db)
    .await?;
    row.map(|row| {
        Ok(Known {
            id: row.try_get("id")?,
            number,
            revision: row.try_get("revision")?,
            status: row.try_get("standing")?,
            contested: row.try_get::<&str, _>("conflict_state")? == "contested",
            aside: row.try_get::<&str, _>("status")? != "active",
            subject: Subject {
                kind: row.try_get("kind")?,
                person: row.try_get("person")?,
                space: row.try_get("space")?,
                visibility: Some(row.try_get("visibility")?),
                entry: row.try_get("visibility_entry")?,
            },
        })
    })
    .transpose()
}
async fn alike(db: &mut SqliteConnection, left: &Known, right: &Known) -> Result<bool> {
    if left.subject.kind == "self" && !settings::get().reflection.self_memory {
        return Err(refused("自我记忆功能未启用。"));
    }
    same_subject(db, &left.subject, &right.subject).await
}
/// Take a fact out of recall. One already set aside by a contradiction only loses that mark.
async fn put_away(db: &mut SqliteConnection, execution: &str, fact: &Known) -> Result<i64> {
    let mut revision = fact.revision;
    if !fact.aside {
        let confidence: Option<f64> = sqlx::query_scalar(
            "SELECT confidence FROM memory_versions WHERE fact=? AND revision=?",
        )
        .bind(&fact.id)
        .bind(revision)
        .fetch_one(&mut *db)
        .await?;
        revise(db, execution, &fact.id, revision, None, confidence).await?;
        revision += 1;
    }
    clear(db, &fact.id).await?;
    Ok(revision)
}
async fn receipt(
    db: &mut SqliteConnection,
    execution: &str,
    key: &str,
    fact: &Known,
    outcome: &str,
) -> Result<()> {
    sqlx::query(
        "INSERT INTO memory_operations SELECT ?,?,?,id,revision,? FROM memory_facts WHERE id=?",
    )
    .bind(execution)
    .bind(format!("{key}:{}", fact.number))
    .bind(hash(&json!([key, outcome, fact.number])))
    .bind(outcome)
    .bind(&fact.id)
    .execute(db)
    .await?;
    Ok(())
}

/// Make one memory of two: the target keeps its text and takes the source's evidence.
pub(crate) async fn merge(
    db: &mut SqliteConnection,
    execution: &str,
    source: i64,
    target: i64,
) -> Result<String> {
    if source == target {
        return Err(refused("不能把一条记忆合并到它自己。"));
    }
    let (Some(source), Some(target)) = (known(db, source).await?, known(db, target).await?) else {
        return Err(refused("没有找到待合并事实。"));
    };
    if !source.standing() {
        return Err(refused("来源记忆已经不在使用，不能合并。"));
    }
    if target.status != "active" {
        return Err(refused("目标记忆不在使用，不能合并。"));
    }
    if !alike(db, &source, &target).await? {
        return Err(refused("两条记忆的人、群或可见范围不同，不能合并。"));
    }
    copy_evidence(db, &source.id, &target.id).await?;
    let revision = put_away(db, execution, &source).await?;
    let key = format!("memory-merge:{}:{}", source.number, target.number);
    sqlx::query("INSERT INTO memory_equivalences(source,target,source_revision,target_revision,execution,operation) VALUES(?,?,?,?,?,?)
        ON CONFLICT(source) DO UPDATE SET target=excluded.target,source_revision=excluded.source_revision,target_revision=excluded.target_revision,
         execution=excluded.execution,operation=excluded.operation")
        .bind(&source.id).bind(&target.id).bind(revision).bind(target.revision).bind(execution).bind(&key).execute(&mut *db).await?;
    receipt(db, execution, &key, &source, "superseded").await?;
    receipt(db, execution, &key, &target, "merged").await?;
    Ok(format!(
        "已合并到事实 #{}。#{} 不再使用，它的原文和证据留在历史里。",
        target.number, source.number
    ))
}

/// Settle a contradiction: the first memory stands, the others are invalid.
pub(crate) async fn resolve(
    db: &mut SqliteConnection,
    execution: &str,
    prefix: &str,
    preferred: i64,
    others: &[i64],
) -> Result<String> {
    let mut numbers: Vec<i64> = vec![];
    for number in others {
        if *number != preferred && !numbers.contains(number) {
            numbers.push(*number);
        }
    }
    if numbers.is_empty() {
        return Err(refused("要写明作废哪一条。"));
    }
    let missing = || refused("没有找到其中一条记忆。");
    let gone = || refused("其中一条记忆已经不在使用，没有修改。");
    let kept = known(db, preferred).await?.ok_or_else(missing)?;
    if !kept.standing() {
        return Err(gone());
    }
    let mut alternatives = vec![];
    for number in numbers {
        let other = known(db, number).await?.ok_or_else(missing)?;
        if !other.standing() {
            return Err(gone());
        }
        if !alike(db, &kept, &other).await? {
            return Err(refused("这些记忆的人、群或可见范围不同，没有修改。"));
        }
        alternatives.push(other);
    }
    let key = format!("memory-resolve:{preferred}");
    for other in &alternatives {
        put_away(db, execution, other).await?;
        receipt(db, execution, &key, other, "retracted").await?;
    }
    if kept.aside {
        // It was set aside while the matter was open: its own words come back.
        let (body, confidence): (String, Option<f64>) = sqlx::query_as(
            "SELECT body,confidence FROM memory_versions WHERE fact=? AND body IS NOT NULL ORDER BY revision DESC LIMIT 1",
        )
        .bind(&kept.id)
        .fetch_optional(&mut *db)
        .await?
        .ok_or_else(|| refused("要保留的原文已经不在，没有修改。"))?;
        depend(db, execution, &kept.id).await?;
        revise(
            db,
            execution,
            &kept.id,
            kept.revision,
            Some(&body),
            confidence,
        )
        .await?;
    }
    if kept.contested {
        clear(db, &kept.id).await?;
        receipt(db, execution, &key, &kept, "resolved").await?;
    }
    Ok(format!(
        "已解决冲突并失效 {} 条争议事实。撤回：逐条 {prefix}memory restore <记忆 ID>",
        alternatives.len()
    ))
}

/// Take what is past its end out of use, as the reads already leave it out.
pub(crate) async fn expire(db: &mut SqliteConnection, execution: &str) -> Result<String> {
    let numbers: Vec<i64> = sqlx::query_scalar(
        "SELECT f.number FROM memory_facts f JOIN extract_fact_details d ON d.fact=f.id
         WHERE f.status='active' AND d.valid_until IS NOT NULL AND julianday(d.valid_until)<=julianday('now') ORDER BY f.number",
    )
    .fetch_all(&mut *db)
    .await?;
    for number in &numbers {
        let fact = known(db, *number).await?.ok_or("memory went away")?;
        put_away(db, execution, &fact).await?;
        receipt(db, execution, "memory-maintenance", &fact, "expired").await?;
    }
    Ok(format!(
        "记忆生命周期维护完成，更新 {} 条事实。",
        numbers.len()
    ))
}

/// Write the whole full-text index again from the memories. It costs nothing.
pub(crate) async fn reindex(db: &mut SqliteConnection) -> Result<String> {
    for statement in [
        "DELETE FROM memory_retrieval_fts",
        "INSERT INTO memory_retrieval_fts(rowid,content,memory_key,category) SELECT number,content,fact_key,category FROM retrieval_documents",
    ] {
        sqlx::query(statement).execute(&mut *db).await?;
    }
    let (facts, indexed, missing, orphans): (i64, i64, i64, i64) = sqlx::query_as(
        "SELECT (SELECT count(*) FROM retrieval_documents),(SELECT count(*) FROM memory_retrieval_fts),
          (SELECT count(*) FROM retrieval_documents WHERE number NOT IN(SELECT rowid FROM memory_retrieval_fts)),
          (SELECT count(*) FROM memory_retrieval_fts WHERE rowid NOT IN(SELECT number FROM retrieval_documents))",
    )
    .fetch_one(db)
    .await?;
    Ok(format!(
        "记忆索引已重建：事实 {facts}，索引 {indexed}，缺失 {missing}，孤儿 {orphans}。"
    ))
}
