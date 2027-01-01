use super::{
    embedding,
    rank::{self, Hit},
    scope::{self, Reader},
};
use crate::{Result, store::Store, tools::contract::Refusal};
use chrono::DateTime;
use futures_util::TryStreamExt;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::BTreeMap;

#[derive(clap::ValueEnum, Serialize, Deserialize, Clone, Copy, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Backend {
    Vec1,
    Exact,
}
#[derive(clap::Args, Serialize, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Query {
    pub execution: String,
    pub actor: String,
    pub operation: String,
    pub text: String,
    #[arg(long)]
    pub start: Option<String>,
    #[arg(long)]
    pub end: Option<String>,
    #[arg(long, default_value_t = 10)]
    pub limit: usize,
    /// How many facts each path keeps. Unset, what the settings say and never fewer than the limit.
    #[arg(long)]
    pub candidates: Option<usize>,
    #[arg(long, value_enum, default_value = "exact")]
    pub backend: Backend,
    #[arg(long)]
    pub explain: bool,
}
impl Query {
    fn candidates(&self, setting: usize) -> usize {
        self.candidates.unwrap_or(setting.max(self.limit))
    }
}
fn date(raw: &Option<String>) -> Result<Option<i64>> {
    raw.as_deref()
        .map(|v| Ok(DateTime::parse_from_rfc3339(v)?.timestamp_millis()))
        .transpose()
}
const ELIGIBLE:&str="SELECT d.*,s.conflict_state FROM retrieval_documents d JOIN memory_fact_states s ON s.id=d.id JOIN json_each(?1) a ON d.id=a.value WHERE
 (d.valid_until IS NULL OR julianday(d.valid_until)>julianday('now')) AND
 (?2 IS NULL OR unixepoch(d.valid_from,'subsec')*1000>=?2) AND (?3 IS NULL OR unixepoch(d.valid_from,'subsec')*1000<?3)";
struct Index {
    profile: String,
    dimension: usize,
    max_chars: usize,
    template_version: u8,
}
struct Flags {
    eligible: i64,
    covered: i64,
    stale: i64,
    provider_failed: bool,
    truncated: bool,
    lexical_missing: i64,
    approximate: bool,
}
async fn authorized(
    conn: &mut SqliteConnection,
    q: &Query,
    target: Option<&super::search_tool::Target>,
) -> Result<String> {
    let reader = Reader::at(conn, &q.execution, &q.actor, false, false).await?;
    let ids = scope::visible(conn, &reader, None, "", i64::MAX).await?;
    let ids = serde_json::to_string(&ids)?;
    super::search_tool::within(conn, target, &reader, &q.execution, ids).await
}
/// search_memory without a query: the memories in scope, most important first, in the shape a
/// search returns.
pub(super) async fn recent(
    store: &Store,
    q: &Query,
    target: Option<&super::search_tool::Target>,
) -> Result<Value> {
    if q.operation.trim().is_empty() || q.limit == 0 {
        return Err("invalid retrieval bounds".into());
    }
    let (start, end) = (date(&q.start)?, date(&q.end)?);
    if matches!((start,end),(Some(a),Some(b)) if a>=b) {
        return Err("invalid half-open dates".into());
    }
    let mut tx = store.readers().begin().await?;
    let ids = authorized(&mut tx, q, target).await?;
    let count: i64 = sqlx::query_scalar(&format!("SELECT count(*) FROM ({ELIGIBLE})"))
        .bind(&ids)
        .bind(start)
        .bind(end)
        .fetch_one(&mut *tx)
        .await?;
    let rows = sqlx::query(&format!("{ELIGIBLE} ORDER BY d.importance DESC,coalesce(d.confidence,0) DESC,d.created_at DESC,d.number LIMIT ?4"))
        .bind(&ids)
        .bind(start)
        .bind(end)
        .bind(i64::try_from(q.limit)?)
        .fetch_all(&mut *tx)
        .await?;
    let items = rows
        .iter()
        .map(|r| {
            let h = hit(r)?;
            Ok(json!({"fact_id":h.number,"revision":h.revision,"fact":h.id,"text":h.text,"conflict_state":h.conflict,"key":h.key,"selection_reason":"listed"}))
        })
        .collect::<Result<Vec<_>>>()?;
    Ok(
        json!({"items":items,"mode":"list","authorized":count,"stale_count":0,"approximate":false,
        "candidate_truncated":false,"truncated":count>i64::try_from(items.len())?,"partial_failure":false}),
    )
}
pub async fn retrieve(store: &Store, q: &Query) -> Result<Value> {
    scoped(store, q, None).await
}
pub(super) async fn scoped(
    store: &Store,
    q: &Query,
    target: Option<&super::search_tool::Target>,
) -> Result<Value> {
    let text = rank::normalize(&q.text);
    if text.is_empty()
        || q.operation.trim().is_empty()
        || q.limit == 0
        || q.candidates
            .is_some_and(|candidates| !(q.limit..=200).contains(&candidates))
    {
        return Err("invalid retrieval bounds".into());
    }
    let (start, end) = (date(&q.start)?, date(&q.end)?);
    if matches!((start,end),(Some(a),Some(b)) if a>=b) {
        return Err("invalid half-open dates".into());
    }
    let settings = &crate::settings::get().retrieval;
    let candidates = q.candidates(settings.lexical_candidates);
    let vectors = store.vectors.as_ref().filter(|_| settings.semantic());
    let index = vectors.map(|e| Index {
        profile: e.profile.identity(),
        dimension: e.profile.dimensions,
        max_chars: e.profile.max_characters,
        template_version: e.profile.template_version,
    });
    let mut vector = None;
    let mut failed = false;
    if index.is_some() {
        // Release this snapshot before leaving the process. An empty eligible pool needs no query purchase.
        let mut tx = store.readers().begin().await?;
        let ids = authorized(&mut tx, q, target).await?;
        let any: bool = sqlx::query_scalar(&format!("SELECT EXISTS({ELIGIBLE})"))
            .bind(ids)
            .bind(start)
            .bind(end)
            .fetch_one(&mut *tx)
            .await?;
        tx.commit().await?;
        if any {
            if q.backend == Backend::Vec1 && !embedding::open_reference(store).await? {
                return Ok(json!({"status":"index_building","backend":"vec1","retryable":true}));
            }
            let receipt =
                embedding::query(store, &q.execution, &q.actor, &q.operation, &text).await;
            vector = receipt
                .ok()
                .and_then(|v| serde_json::from_value::<Vec<f32>>(v["vector"].clone()).ok());
            failed = vector.is_none()
        }
    }
    // All actual selection, scoring and returned bodies now share a fresh authorization snapshot.
    let mut tx = store.readers().begin().await?;
    let ids = authorized(&mut tx, q, target).await?;
    let eligible = format!("WITH eligible AS MATERIALIZED ({ELIGIBLE})");
    // A search without its index is refused by one stable code; it never falls back to a scan.
    let (count,lexical_missing):(i64,i64)=sqlx::query_as(&format!("{eligible} SELECT count(*),count(*)-count(f.rowid) FROM eligible d LEFT JOIN memory_retrieval_fts f ON f.rowid=d.number")).bind(&ids).bind(start).bind(end).fetch_one(&mut *tx).await.map_err(|e| -> Box<dyn std::error::Error + Send + Sync> {
        if e.to_string().contains("memory_retrieval_fts") {
            Refusal::new("memory_index_unavailable", "记忆索引暂不可用").into()
        } else {
            e.into()
        }
    })?;
    let mut flags = Flags {
        eligible: count,
        covered: 0,
        stale: 0,
        provider_failed: failed,
        truncated: false,
        lexical_missing,
        approximate: false,
    };
    let mut hits = BTreeMap::new();
    let terms = rank::lexical::Terms::new(&text);
    let b = Binding {
        eligible: &eligible,
        ids: &ids,
        start,
        end,
    };
    let mut documents = BTreeMap::new();
    // The FTS expression contains only quoted alphanumeric tokens. Batch
    // all terms: the batch size is not a limit on the query.
    let mut indexed = std::collections::BTreeSet::new();
    if !terms.index.is_empty() {
        let expressions = expressions(&terms.index, settings.query_terms);
        let sql = format!(
            "{eligible} SELECT d.number FROM json_each(?4) words CROSS JOIN memory_retrieval_fts ON memory_retrieval_fts MATCH words.value JOIN eligible d ON d.number=memory_retrieval_fts.rowid WHERE memory_retrieval_fts.rank MATCH 'bm25(1.0,4.0,2.0)' GROUP BY d.number ORDER BY sum(memory_retrieval_fts.rank),d.number LIMIT ?5"
        );
        let ids_in_order = sqlx::query_scalar::<_, i64>(&sql)
            .bind(&ids)
            .bind(start)
            .bind(end)
            .bind(serde_json::to_string(&expressions)?)
            .bind(i64::try_from(candidates + 1)?)
            .fetch_all(&mut *tx)
            .await?;
        flags.truncated |= ids_in_order.len() > candidates;
        indexed.extend(ids_in_order.into_iter().take(candidates));
    }
    {
        let mut scanned = BTreeMap::new();
        // Names and episode titles are mutable and are read in the same
        // authorization snapshot. A private document never contributes to IDF.
        // A person_group fact is about the person, so its group's name does not find it.
        let sql=format!("{eligible} SELECT d.*,coalesce(f.title,'') AS title,
            CASE WHEN d.scope_type='group' THEN coalesce((SELECT c.name FROM contact_spaces c WHERE c.space_key=d.space OR c.id=lower(d.space)),'')
            ELSE coalesce(root.name,'')||' '||coalesce((SELECT group_concat(n.name,' ') FROM person_names n WHERE n.person=root.id),'') END AS entity
            FROM eligible d JOIN memory_facts f ON f.id=d.id
            LEFT JOIN persons p ON p.id=d.person AND p.enabled
            LEFT JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled
            ORDER BY d.number");
        let mut rows = sqlx::query(&sql)
            .bind(&ids)
            .bind(start)
            .bind(end)
            .fetch(&mut *tx);
        while let Some(row) = rows.try_next().await? {
            let h = hit(&row)?;
            let doc = rank::lexical::Document {
                entity: rank::normalize(row.try_get("entity")?),
                title: rank::normalize(row.try_get("title")?),
                key: rank::normalize(&format!("{} {}", h.key, h.category)),
                body: rank::normalize(&h.text),
            };
            let score = terms.scan_score(&doc);
            if score != 0 {
                scanned.insert((score, h.importance, h.number), (h, doc));
                if scanned.len() > candidates {
                    flags.truncated = true;
                    let (_, (removed, doc)) = scanned.pop_first().unwrap();
                    if indexed.contains(&removed.number) {
                        documents.insert(removed.number, doc);
                        hits.insert(removed.number, removed);
                    }
                }
            } else if indexed.contains(&h.number) {
                documents.insert(h.number, doc);
                hits.insert(h.number, h);
            }
        }
        for (h, doc) in scanned.into_values() {
            documents.insert(h.number, doc);
            hits.insert(h.number, h);
        }
    }
    if count > 0
        && let Some(index) = &index
    {
        let route = Semantic {
            index,
            query: vector.as_deref(),
            limit: q.candidates(settings.semantic_candidates),
        };
        if q.backend == Backend::Vec1 {
            native(&mut tx, &b, &route, &mut hits, &mut flags).await?;
        } else {
            semantic(
                &mut tx,
                &b,
                index,
                vector.as_deref(),
                route.limit,
                &mut hits,
                &mut flags,
            )
            .await?;
        }
    }
    // A semantic-only candidate is also part of the IDF denominator.
    for (&id, h) in &hits {
        documents
            .entry(id)
            .or_insert_with(|| rank::lexical::Document {
                entity: String::new(),
                title: String::new(),
                key: rank::normalize(&format!("{} {}", h.key, h.category)),
                body: rank::normalize(&h.text),
            });
    }
    let scores = terms.scores(&documents);
    hits.retain(|id, h| {
        h.lexical = scores.get(id).copied();
        h.lexical.is_some() || h.semantic.is_some()
    });
    let candidate_truncated = flags.truncated;
    flags.truncated |= hits.len() > q.limit;
    let items = rank::global(hits, &text, q.limit, &settings.fusion);
    let mut result = json!({"items":items,"mode":if index.is_some(){"hybrid"}else{"lexical-only"},"authorized":flags.eligible,"covered":if index.is_some(){Some(flags.covered)}else{None},"stale":flags.stale>0,"stale_count":flags.stale,"lexical_missing":flags.lexical_missing,"backend":if index.is_none(){"lexical"}else if q.backend==Backend::Vec1{"vec1"}else{"exact"},"approximate":flags.approximate,"candidate_truncated":candidate_truncated,"truncated":flags.truncated,"partial_failure":flags.lexical_missing>0||index.is_some()&&(flags.provider_failed||flags.covered<flags.eligible),"provider_failure":flags.provider_failed});
    if q.explain
        && count > 0
        && let Some(index) = &index
    {
        let sql = if q.backend == Backend::Exact {
            scan_sql(&eligible)
        } else {
            metadata_sql(&eligible, &super::index::table(&index.profile)?)
        };
        let rows = sqlx::query(&format!("EXPLAIN QUERY PLAN {sql}"))
            .bind(&ids)
            .bind(start)
            .bind(end)
            .bind(&index.profile)
            .fetch_all(&mut *tx)
            .await?;
        let mut plans: Vec<String> = rows.iter().map(|r| r.get("detail")).collect();
        if q.backend == Backend::Vec1 {
            let name = super::index::table(&index.profile)?;
            let explain = format!("EXPLAIN QUERY PLAN {}", super::index::nearest_sql(&name));
            let rows = sqlx::query(&explain)
                .bind(Vec::<u8>::new())
                .bind("{}")
                .bind("[]")
                .fetch_all(&mut *tx)
                .await?;
            plans.extend(rows.iter().map(|r| r.get::<String, _>("detail")));
        }
        result["semantic_eqp"] = json!(plans);
    }
    Ok(result)
}
fn expressions(words: &[String], size: usize) -> Vec<String> {
    words
        .chunks(size)
        .map(|words| {
            words
                .iter()
                .map(|v| format!("\"{v}\""))
                .collect::<Vec<_>>()
                .join(" OR ")
        })
        .collect()
}
fn hit(r: &sqlx::sqlite::SqliteRow) -> Result<Hit> {
    Ok(Hit {
        number: r.try_get("number")?,
        revision: r.try_get("revision")?,
        id: r.try_get("id")?,
        text: r.try_get("content")?,
        conflict: r.try_get("conflict_state")?,
        importance: r.try_get("importance")?,
        updated: r.try_get("created_at")?,
        confidence: r
            .try_get::<Option<f64>, _>("confidence")?
            .unwrap_or_default(),
        key: r.try_get("fact_key")?,
        category: r.try_get("category")?,
        lexical: None,
        semantic: None,
    })
}
struct Binding<'a> {
    eligible: &'a str,
    ids: &'a str,
    start: Option<i64>,
    end: Option<i64>,
}
async fn semantic(
    conn: &mut SqliteConnection,
    b: &Binding<'_>,
    index: &Index,
    q: Option<&[f32]>,
    limit: usize,
    hits: &mut BTreeMap<i64, Hit>,
    flags: &mut Flags,
) -> Result<()> {
    use embedding::profile::{digest, document};
    let eligible = b.eligible;
    let query = scan_sql(eligible);
    let mut top = Vec::new();
    let mut rows = sqlx::query(&query)
        .bind(b.ids)
        .bind(b.start)
        .bind(b.end)
        .bind(&index.profile)
        .fetch(&mut *conn);
    while let Some(r) = rows.try_next().await? {
        let Some(vector) = r.get::<Option<&[u8]>, _>("vector") else {
            continue;
        };
        let projection = document(
            r.get("kind"),
            r.get("category"),
            r.get("fact_key"),
            r.get("content"),
            index.max_chars,
            index.template_version,
        );
        if r.get::<i64, _>("indexed_revision") != r.get::<i64, _>("revision")
            || r.get::<i64, _>("dimension") != i64::try_from(index.dimension)?
            || r.get::<&str, _>("content_hash") != digest(projection.as_bytes())
        {
            flags.stale += 1;
            continue;
        }
        if let Some(q) = q {
            match rank::cosine(vector, q) {
                Ok(score) => {
                    let mut h = hit(&r)?;
                    h.semantic = Some(score);
                    top.push((score, h));
                }
                Err(_) => {
                    flags.stale += 1;
                    continue;
                }
            }
        }
        flags.covered += 1;
        if top.len() >= 2 * limit {
            keep_top(&mut top, limit);
            flags.truncated = true;
        }
    }
    flags.truncated |= top.len() > limit;
    keep_top(&mut top, limit);
    for (score, h) in top {
        hits.entry(h.number)
            .and_modify(|h| h.semantic = Some(score))
            .or_insert(h);
    }
    Ok(())
}

fn keep_top(top: &mut Vec<(f64, Hit)>, limit: usize) {
    top.sort_by(|a, b| b.0.total_cmp(&a.0).then(a.1.number.cmp(&b.1.number)));
    top.truncate(limit);
}

struct Semantic<'a> {
    index: &'a Index,
    query: Option<&'a [f32]>,
    limit: usize,
}
async fn native(
    conn: &mut SqliteConnection,
    b: &Binding<'_>,
    route: &Semantic<'_>,
    hits: &mut BTreeMap<i64, Hit>,
    flags: &mut Flags,
) -> Result<()> {
    use embedding::profile::{digest, document};
    let idx = route.index;
    let table = super::index::table(&idx.profile)?;
    // Version and content checks happen before Vec1's candidate limit. Never select
    // global nearest neighbors and then remove forbidden or stale items.
    let sql = metadata_sql(b.eligible, &table);
    let mut verified = Vec::new();
    {
        let mut rows = sqlx::query(&sql)
            .bind(b.ids)
            .bind(b.start)
            .bind(b.end)
            .bind(&idx.profile)
            .fetch(&mut *conn);
        while let Some(r) = rows.try_next().await? {
            let Some(hash) = r.try_get::<Option<&str>, _>("current_hash")? else {
                continue;
            };
            let current = digest(
                document(
                    r.get("kind"),
                    r.get("category"),
                    r.get("fact_key"),
                    r.get("content"),
                    idx.max_chars,
                    idx.template_version,
                )
                .as_bytes(),
            );
            if hash != current
                || r.get::<i64, _>("revision") != r.get::<i64, _>("vector_revision")
                || r.get::<i64, _>("dim") != idx.dimension as i64
                || r.get::<i64, _>("bytes") != 4 * idx.dimension as i64
            {
                flags.stale += 1;
                continue;
            }
            if !r.get::<bool, _>("present") || r.get::<Option<i64>, _>("indexed").is_none() {
                continue;
            }
            if r.get::<i64, _>("indexed") != r.get::<i64, _>("revision")
                || r.get::<Option<&str>, _>("indexed_hash") != Some(hash)
            {
                flags.stale += 1;
                continue;
            }
            verified.push(r.get("number"));
        }
    }
    flags.covered = i64::try_from(verified.len())?;
    let Some(query) = route.query else {
        return Ok(());
    };
    flags.approximate = verified.len() > route.limit;
    flags.truncated |= flags.approximate;
    let ids = super::index::nearest(conn, &idx.profile, &verified, query, route.limit).await?;
    let selected=sqlx::query("SELECT d.*,s.conflict_state,v.vector FROM json_each(?1) selected JOIN retrieval_documents d ON d.number=selected.value JOIN memory_fact_states s ON s.id=d.id JOIN retrieval_index_members m ON m.fact=d.id AND m.profile=?2 JOIN fact_vectors v ON v.fact=d.id AND v.profile=m.profile AND v.content_hash=m.content_hash AND v.revision=d.revision")
        .bind(serde_json::to_string(&ids)?).bind(&idx.profile).fetch_all(conn).await?;
    for row in selected {
        let mut h = hit(&row)?;
        let Ok(score) = rank::cosine(row.get("vector"), query) else {
            flags.stale += 1;
            flags.covered -= 1;
            continue;
        };
        h.semantic = Some(score);
        hits.entry(h.number)
            .and_modify(|old| old.semantic = Some(score))
            .or_insert(h);
    }
    Ok(())
}

fn scan_sql(eligible: &str) -> String {
    format!(
        "{eligible} SELECT d.*,v.vector,v.dimension,v.content_hash,v.revision AS indexed_revision FROM eligible d LEFT JOIN fact_vectors v ON v.fact=d.id AND v.purpose='document' AND v.profile=?4 ORDER BY d.number"
    )
}

fn metadata_sql(eligible: &str, table: &str) -> String {
    format!(
        "{} SELECT d.*,m.revision AS indexed,m.content_hash AS indexed_hash,v.content_hash AS current_hash,v.dimension AS dim,length(v.vector) AS bytes,v.revision AS vector_revision,EXISTS(SELECT 1 FROM {table} n WHERE n.rowid=d.number) AS present FROM eligible d LEFT JOIN retrieval_index_members m ON m.fact=d.id AND m.profile=?4 LEFT JOIN fact_vectors v ON v.rowid=(SELECT max(rowid) FROM fact_vectors v2 WHERE v2.fact=d.id AND v2.profile=?4 AND v2.purpose='document') ORDER BY d.number",
        eligible
    )
}

/// Dream's lexical fallback takes the entire readable partition, never a
/// search result page. Two facts with unlike visibility have separate IDFs.
pub(super) async fn text_groups(store: &Store, execution: &str, actor: &str) -> Result<Value> {
    if store.vectors.is_some() {
        return Err("text grouping requires an unconfigured embedding route".into());
    }
    let mut tx = store.readers().begin().await?;
    let reader = Reader::at(&mut tx, execution, actor, false, false).await?;
    let ids = scope::visible(&mut tx, &reader, None, "", i64::MAX).await?;
    let mut partitions = BTreeMap::<String, BTreeMap<i64, String>>::new();
    let sql = format!(
        "WITH eligible AS MATERIALIZED ({ELIGIBLE})
        SELECT d.number,d.fact_key,d.content,
        json_array(d.scope_type,coalesce(p.current_root,p.id),d.space,d.kind,f.visibility,
          coalesce(peer.current_root,peer.id),visible.space) AS bucket
        FROM eligible d JOIN memory_facts f ON f.id=d.id
        LEFT JOIN persons p ON p.id=d.person
        LEFT JOIN entries visible ON visible.id=f.visibility_entry
        LEFT JOIN assignments a ON a.id=visible.actor_stage
        LEFT JOIN persons peer ON peer.id=a.original_person
        WHERE d.conflict_state='clear' AND (f.visibility<>'private' OR peer.enabled)
          AND (f.visibility<>'group' OR visible.space IS NOT NULL)"
    );
    let rows = sqlx::query(&sql)
        .bind(serde_json::to_string(&ids)?)
        .bind(None::<i64>)
        .bind(None::<i64>)
        .fetch_all(&mut *tx)
        .await?;
    for row in rows {
        let text = format!(
            "{} {}",
            row.try_get::<&str, _>("fact_key")?,
            row.try_get::<&str, _>("content")?
        );
        partitions
            .entry(row.try_get("bucket")?)
            .or_default()
            .insert(row.try_get("number")?, text);
    }
    let mut result = BTreeMap::new();
    for group in partitions.values() {
        result.extend(rank::lexical::neighbors(group));
    }
    Ok(json!({"mode":"lexical-only","neighbors":result}))
}

#[cfg(test)]
mod tests {
    use super::expressions;

    #[test]
    fn every_word_is_searched_whatever_one_expression_carries() {
        let words = ["a", "b", "c"].map(String::from);
        assert_eq!(expressions(&words, 2), ["\"a\" OR \"b\"", "\"c\""]);
        assert_eq!(expressions(&words, 64), ["\"a\" OR \"b\" OR \"c\""]);
    }
}
