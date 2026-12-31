use super::{
    profile::{Profile, bounded, digest, document},
    *,
};
use crate::{identity::new_id, model::attempt, runtime::execution};
use sqlx::{Row, SqliteConnection};

const SELECT_FACT:&str="SELECT f.id,f.revision,f.created_execution,v.execution,coalesce(d.kind,'fact') AS kind,coalesce(d.category,'') AS category,f.fact_key,v.body,
 coalesce((SELECT e.entry_id FROM executions x JOIN events e ON e.id=x.source WHERE x.id=f.created_execution),
 (SELECT conversation FROM executions x JOIN main_origins o ON o.ref=x.origin WHERE x.id=f.created_execution)) AS entry
 FROM memory_facts f JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision LEFT JOIN extract_fact_details d ON d.fact=f.id
 WHERE f.status='active' AND v.body IS NOT NULL";
/// A memory an upgrade took over waits for the operator: see `upgrade_vector_holds`.
const MISSING:&str=" AND NOT EXISTS(SELECT 1 FROM upgrade_vector_holds h WHERE h.fact=f.id AND h.revision=f.revision) AND NOT EXISTS(SELECT 1 FROM fact_vectors z WHERE z.fact=f.id AND z.revision=f.revision AND z.profile=?1)
 AND NOT EXISTS(SELECT 1 FROM embedding_items i JOIN embedding_requests j ON j.logical=i.logical WHERE i.fact=f.id AND i.revision=f.revision AND i.state NOT IN('released','stale') AND j.profile=?1)";
/// Documents whose refusal upstream retries by itself (429, 5xx, never connected), once
/// MEMORY_EMBEDDING_RETRY_INITIAL_SECONDS has passed. The delay is flat and has no attempt
/// limit. Only a refusal that proves no work was done is asked again: one that reported usage, a
/// gateway timeout and an unknown outcome may have been paid for.
fn due() -> String {
    let seconds = crate::settings::get().embedding.retry_seconds;
    format!("SELECT i.rowid FROM embedding_items i JOIN embedding_requests j ON j.logical=i.logical
 JOIN model_attempts a ON a.logical=i.logical
 WHERE i.state='missing' AND j.profile=?1 AND j.state='failed' AND a.state='rejected' AND a.not_accepted
 AND a.refusal IN('rate_limited','quota_exhausted','unavailable','connect_failed')
 AND a.received_at<datetime('now','-{seconds} seconds')")
}
pub async fn needs(store: &Store, p: &Profile) -> Result<bool> {
    let due = due();
    Ok(sqlx::query_scalar(&format!("SELECT EXISTS({SELECT_FACT}{MISSING}) OR EXISTS({due}) OR EXISTS(SELECT 1 FROM embedding_requests j WHERE j.profile=?1 AND j.state='prepared' AND j.purpose!='query')"))
        .bind(p.identity()).fetch_one(store.readers()).await?)
}
async fn dependency(conn: &mut SqliteConnection, exec: &str, source_exec: &str) -> Result<()> {
    sqlx::query("INSERT OR IGNORE INTO main_dependencies SELECT ?1,e.id FROM events e WHERE e.id IN(SELECT source FROM executions WHERE id=?2 UNION SELECT event FROM main_dependencies WHERE execution=?2)")
        .bind(exec).bind(source_exec).execute(conn).await?;
    Ok(())
}
async fn root(conn: &mut SqliteConnection, entry: &str, parent: Option<&str>) -> Result<String> {
    let exec = new_id(conn).await?;
    let origin = format!("embedding:{exec}");
    sqlx::query("INSERT INTO main_origins(ref,kind,conversation,parent) VALUES(?,'embedding',?,?)")
        .bind(&origin)
        .bind(entry)
        .bind(parent)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT INTO executions(id,origin,state) VALUES(?,?,'running')")
        .bind(&exec)
        .bind(origin)
        .execute(&mut *conn)
        .await?;
    if let Some(parent) = parent {
        dependency(conn, &exec, parent).await?;
        // The registered internal child may only inherit its original parent's budget.
        let root:String=sqlx::query_scalar("SELECT m.root FROM budget_members m JOIN main_origins o ON o.parent=m.execution JOIN executions x ON x.origin=o.ref WHERE x.id=? AND o.kind='embedding'").bind(&exec).fetch_one(&mut *conn).await?;
        sqlx::query("INSERT INTO budget_members VALUES(?,?)")
            .bind(&exec)
            .bind(root)
            .execute(&mut *conn)
            .await?;
    } else {
        execution::root(conn, &exec, 1, 2_000_000, Some(0)).await?;
    }
    Ok(exec)
}
struct Pending<'a> {
    exec: &'a str,
    id: &'a str,
    purpose: &'a str,
    cache: Option<&'a str>,
    texts: &'a [String],
}
async fn reserve(conn: &mut SqliteConnection, p: &Profile, job: Pending<'_>) -> Result<()> {
    let wire = p.wire(job.texts, job.purpose == "query").to_string();
    let activation = format!("embedding:{}", job.exec);
    execution::activate(conn, job.exec, &activation, &p.identity()).await?;
    attempt::apply(
        conn,
        &attempt::Action::Reserve(attempt::Reservation {
            activation,
            logical: job.id.to_string(),
            input: i64::try_from(wire.chars().count())?,
            output: 0,
            safe_rate_limit_once: false,
            native_tools: false,
            request: wire,
            kind: None,
            chain: None,
            task: None,
            continuation: None,
            ask: None,
        }),
    )
    .await?;
    sqlx::query("INSERT INTO embedding_requests(logical,profile,dimension,purpose,execution,cache_key,privacy_epoch,state,expected) SELECT ?,?,?,?,?,?,epoch,'prepared',? FROM embedding_privacy")
        .bind(job.id).bind(p.identity()).bind(i64::try_from(p.dimensions)?).bind(job.purpose).bind(job.exec).bind(job.cache).bind(i64::try_from(job.texts.len())?).execute(conn).await?;
    Ok(())
}
pub async fn documents(conn: &mut SqliteConnection, p: &Profile) -> Result<Value> {
    let active:Option<String>=sqlx::query_scalar("SELECT logical FROM embedding_requests WHERE profile=? AND purpose!='query' AND state='prepared' ORDER BY rowid LIMIT 1").bind(p.identity()).fetch_optional(&mut *conn).await?;
    if let Some(id) = active {
        return Ok(json!({"logical":id}));
    }
    // A released slot is what an operator's retry leaves too: a fresh request takes it.
    let due = due();
    sqlx::query(&format!(
        "UPDATE embedding_items SET state='released' WHERE rowid IN({due})"
    ))
    .bind(p.identity())
    .execute(&mut *conn)
    .await?;
    let rows = sqlx::query(&format!(
        "{SELECT_FACT}{MISSING} ORDER BY f.number LIMIT ?2"
    ))
    .bind(p.identity())
    .bind(i64::try_from(p.batch_size)?)
    .fetch_all(&mut *conn)
    .await?;
    prepare_documents(conn, p, rows, None).await
}
async fn prepare_documents(
    conn: &mut SqliteConnection,
    p: &Profile,
    rows: Vec<sqlx::sqlite::SqliteRow>,
    parent: Option<&str>,
) -> Result<Value> {
    let Some(first) = rows.first() else {
        return Ok(Value::Null);
    };
    let entry: &str = first.try_get("entry")?;
    let purpose = |r: &sqlx::sqlite::SqliteRow| -> Result<&'static str> {
        Ok(if r.try_get::<i64, _>("revision")? > 1 {
            "reembed"
        } else {
            "document"
        })
    };
    let mut items = Vec::new();
    let mut texts = Vec::new();
    let mut kind = None;
    for row in &rows {
        if row.try_get::<&str, _>("entry")? != entry {
            continue;
        }
        let id: &str = row.try_get("id")?;
        let previous:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM embedding_items i JOIN embedding_requests j ON j.logical=i.logical WHERE fact=? AND (j.profile!=? OR i.revision!=?))").bind(id).bind(p.identity()).bind(row.try_get::<i64,_>("revision")?).fetch_one(&mut *conn).await?;
        let k = if previous { "reembed" } else { purpose(row)? };
        if *kind.get_or_insert(k) != k {
            continue;
        }
        let text = document(
            row.try_get("kind")?,
            row.try_get("category")?,
            row.try_get("fact_key")?,
            row.try_get("body")?,
            p.max_characters,
            p.template_version,
        );
        items.push((row, digest(text.as_bytes())));
        texts.push(text);
    }
    let exec = root(conn, entry, parent).await?;
    let logical = format!("embed-doc:{exec}");
    for (row, _) in &items {
        dependency(conn, &exec, row.try_get("execution")?).await?;
        dependency(conn, &exec, row.try_get("created_execution")?).await?;
        sqlx::query("INSERT OR IGNORE INTO main_dependencies SELECT ?1,e.id FROM events e JOIN memory_evidence me ON me.fact=?2 WHERE me.event=e.id OR e.id IN(SELECT source FROM executions WHERE id=me.origin_execution UNION SELECT event FROM main_dependencies WHERE execution=me.origin_execution)").bind(&exec).bind(row.try_get::<&str,_>("id")?).execute(&mut *conn).await?;
    }
    reserve(
        conn,
        p,
        Pending {
            exec: &exec,
            id: &logical,
            purpose: kind.ok_or("missing embedding purpose")?,
            cache: None,
            texts: &texts,
        },
    )
    .await?;
    for (i, (row, hash)) in items.iter().enumerate() {
        sqlx::query("INSERT INTO embedding_items VALUES(?,?,?,?,?,'pending')")
            .bind(&logical)
            .bind(i64::try_from(i)?)
            .bind(row.try_get::<&str, _>("id")?)
            .bind(row.try_get::<i64, _>("revision")?)
            .bind(hash)
            .execute(&mut *conn)
            .await?;
    }
    Ok(json!({"logical":logical}))
}
/// A memory whose request nobody knows the end of keeps what it has: it is not asked for again.
const OUT: &str =
    "EXISTS(SELECT 1 FROM embedding_items i JOIN embedding_requests j ON j.logical=i.logical
 WHERE i.fact=f.id AND i.revision=f.revision AND i.state IN('pending','unknown') AND j.profile=?1)";
/// What a rebuild asks for again and what it leaves alone, told apart from every other such set.
pub(super) async fn rebuildable(conn: &mut SqliteConnection, p: &Profile) -> Result<Set> {
    use sha2::{Digest, Sha256};
    let profile = p.identity();
    let rows: Vec<(String, i64, bool)> = sqlx::query_as(&format!(
        "SELECT f.id,f.revision,{OUT} FROM memory_facts f
         JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
         WHERE f.status='active' AND v.body IS NOT NULL ORDER BY f.id"
    ))
    .bind(&profile)
    .fetch_all(conn)
    .await?;
    let (mut again, mut left) = ((0i64, Sha256::new()), (0i64, Sha256::new()));
    for (fact, revision, out) in rows {
        let (count, digest) = if out { &mut left } else { &mut again };
        *count += 1;
        digest.update(format!("{fact} {revision}\n"));
    }
    let batch = i64::try_from(p.batch_size)?.max(1);
    Ok(Set {
        profile,
        cost: (again.0, (again.0 + batch - 1) / batch, left.0),
        again: format!("{:x}", again.1.finalize()),
        left: format!("{:x}", left.1.finalize()),
    })
}
pub(super) async fn retry(conn: &mut SqliteConnection, profile: &str) -> Result<Value> {
    let n=sqlx::query("UPDATE embedding_items SET state='released' WHERE state='missing' AND logical IN(SELECT logical FROM embedding_requests WHERE profile=? AND state IN('partial','failed','erased'))").bind(profile).execute(&mut *conn).await?.rows_affected();
    // Memories an upgrade took over wait for exactly this request.
    let held = sqlx::query("DELETE FROM upgrade_vector_holds")
        .execute(conn)
        .await?
        .rows_affected();
    Ok(json!({"released_missing":n+held}))
}
/// Do what a person asked with the vectors, if they still may, once for each request: a repeat gets the first
/// answer, whichever profile is in use by then.
pub(super) async fn managed(
    conn: &mut SqliteConnection,
    p: &Profile,
    authority: &Authority,
    request: &str,
    task: &Task,
) -> Result<Value> {
    crate::operator::config::authorize(conn, None, authority, "control.memory.rebuild").await?;
    let key = format!("embedding-task:{request}");
    let done: Option<String> = sqlx::query_scalar("SELECT value FROM core_meta WHERE key=?")
        .bind(&key)
        .fetch_optional(&mut *conn)
        .await?;
    if let Some(done) = done {
        let done: Value = serde_json::from_str(&done)?;
        return Ok(done["result"].clone());
    }
    let profile = p.identity();
    let (name, result) = match task {
        Task::Retry => ("retry", retry(conn, &profile).await?),
        Task::Purge => ("purge-old", purge(conn, &profile).await?),
        Task::Rebuild(seen) => {
            if rebuildable(conn, p).await? != *seen {
                return Err("version_conflict".into());
            }
            ("rebuild", rebuild(conn, &profile).await?)
        }
    };
    sqlx::query("INSERT INTO core_meta(key,value) VALUES(?,?)")
        .bind(key)
        .bind(json!({"task":name,"profile":profile,"result":result}).to_string())
        .execute(conn)
        .await?;
    Ok(result)
}
/// Queue every active memory's vector again.
async fn rebuild(conn: &mut SqliteConnection, profile: &str) -> Result<Value> {
    for statement in [
        format!("DELETE FROM fact_vectors WHERE profile=?1 AND fact IN(SELECT f.id FROM memory_facts f WHERE NOT {OUT})"),
        "UPDATE embedding_items SET state='released' WHERE state IN('stored','missing') AND logical IN(SELECT logical FROM embedding_requests WHERE profile=?1 AND purpose<>'query')".into(),
        "DELETE FROM upgrade_vector_holds WHERE ?1<>''".into(),
    ] {
        sqlx::query(&statement)
            .bind(profile)
            .execute(&mut *conn)
            .await?;
    }
    let queued: i64 = sqlx::query_scalar(&format!("SELECT count(*) FROM({SELECT_FACT}{MISSING})"))
        .bind(profile)
        .fetch_one(&mut *conn)
        .await?;
    Ok(json!({"queued":queued}))
}
/// Drop the vectors, the index and the paid marks of every profile but the one in use, those an installed
/// maintenance policy names and those with a request under way.
async fn purge(conn: &mut SqliteConnection, current: &str) -> Result<Value> {
    let mut used = crate::host::maintenance::embedding_profiles(conn).await?;
    used.push(current.to_owned());
    let old: Vec<String> = sqlx::query_scalar(
        "SELECT profile FROM(SELECT profile FROM fact_vectors UNION SELECT profile FROM retrieval_profiles) p
         WHERE profile NOT IN(SELECT value FROM json_each(?))
          AND NOT EXISTS(SELECT 1 FROM embedding_requests j WHERE j.profile=p.profile AND j.state='prepared') ORDER BY profile",
    )
    .bind(serde_json::to_string(&used)?)
    .fetch_all(&mut *conn)
    .await?;
    for profile in &old {
        let table = crate::memory::index::table(profile)?;
        for statement in [
            "DELETE FROM fact_vectors WHERE profile=?",
            "DELETE FROM retrieval_index_queue WHERE profile=?",
            "DELETE FROM retrieval_index_members WHERE profile=?",
            "DELETE FROM retrieval_profiles WHERE profile=?",
            "UPDATE embedding_items SET state='released' WHERE state IN('stored','missing') AND logical IN(SELECT logical FROM embedding_requests WHERE profile=?)",
        ] {
            sqlx::query(statement)
                .bind(profile)
                .execute(&mut *conn)
                .await?;
        }
        sqlx::query(&format!("DROP TABLE IF EXISTS {table}"))
            .execute(&mut *conn)
            .await?;
    }
    Ok(json!({"purged":old.len()}))
}
pub async fn query_job(
    conn: &mut SqliteConnection,
    p: &Profile,
    exec: &str,
    actor: &str,
    op: &str,
    raw: &str,
) -> Result<Value> {
    let reader = crate::memory::scope::Reader::at(conn, exec, actor, false, true).await?;
    let text = bounded(raw, p.max_characters, p.template_version);
    if text.is_empty() || op.trim().is_empty() || op.len() > 256 {
        return Err("nonempty bounded query and operation required".into());
    }
    let profile = p.identity();
    let cache = digest(format!("{profile}\0{text}").as_bytes());
    let logical = format!(
        "embed-query:{}",
        digest(json!([exec, op]).to_string().as_bytes())
    );
    if let Some(row)=sqlx::query("SELECT profile,cache_key,state,privacy_epoch=(SELECT epoch FROM embedding_privacy) AS valid FROM embedding_requests WHERE logical=?").bind(&logical).fetch_optional(&mut *conn).await?{
        if row.get::<&str,_>("profile")!=profile || row.get::<Option<&str>,_>("cache_key")!=Some(cache.as_str()) || !row.get::<bool,_>("valid"){return Err("original embedding query unavailable or changed".into())}
        if row.get::<&str,_>("state")=="done" {
            let raw:String=sqlx::query_scalar("SELECT response FROM model_attempts WHERE logical=? AND state='response'").bind(&logical).fetch_one(&mut *conn).await?;
            let values=p.rows(&serde_json::from_str(&raw)?,1);
            return Ok(json!({"vector":values[0],"original":true,"profile":profile}));
        }
        return Ok(json!({"logical":logical}));
    }
    let hit=sqlx::query("SELECT cache_key,profile,epoch=(SELECT epoch FROM embedding_privacy) AS current FROM embedding_query_hits WHERE logical=?").bind(&logical).fetch_optional(&mut *conn).await?;
    if let Some(row) = &hit
        && (!row.get::<bool, _>("current")
            || row.get::<Option<&str>, _>("cache_key") != Some(&cache)
            || row.get::<&str, _>("profile") != profile)
    {
        return Err("cached operation erased or request changed".into());
    }
    if let Some(v) = sqlx::query_scalar::<_, String>(
        "SELECT vector FROM temp.embedding_cache WHERE key=? AND expires>unixepoch()",
    )
    .bind(&cache)
    .fetch_optional(&mut *conn)
    .await?
    {
        sqlx::query("INSERT OR IGNORE INTO embedding_query_hits SELECT ?,?,?,?,epoch FROM embedding_privacy")
            .bind(&logical).bind(exec).bind(&profile).bind(&cache).execute(&mut *conn).await?;
        return Ok(
            json!({"vector":serde_json::from_str::<Value>(&v)?,"cached":true,"profile":profile}),
        );
    }
    if hit.is_some() {
        return Err("original cached vector expired; use a new request".into());
    }
    let child = root(conn, &reader.base.home, Some(exec)).await?;
    reserve(
        conn,
        p,
        Pending {
            exec: &child,
            id: &logical,
            purpose: "query",
            cache: Some(&cache),
            texts: &[text],
        },
    )
    .await?;
    Ok(json!({"logical":logical}))
}
pub async fn dispatch(conn: &mut SqliteConnection, p: &Profile, id: &str) -> Result<Value> {
    let row = sqlx::query("SELECT execution,state,profile FROM embedding_requests WHERE logical=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    if row.get::<&str, _>("profile") != p.identity() || row.get::<&str, _>("state") != "prepared" {
        return Err("original embedding request not dispatchable".into());
    }
    execution::eligible(conn, row.try_get("execution")?).await?;
    let res = attempt::apply(
        conn,
        &attempt::Action::Dispatch {
            logical: id.into(),
            attempt: format!("{id}:0"),
            next: None,
        },
    )
    .await?;
    Ok(res)
}
/// A request whose execution an erasure fenced can neither be sent nor stored. End it, so the worker goes on:
/// documents it never sent are free for a new request, and those it sent stay unknown and are not sent again,
/// because they may have been paid for.
pub(super) async fn withdraw(conn: &mut SqliteConnection) -> Result<()> {
    const FENCED: &str = "SELECT r.logical FROM embedding_requests r JOIN executions x ON x.id=r.execution
      WHERE (r.state='prepared' OR EXISTS(SELECT 1 FROM embedding_items i WHERE i.logical=r.logical AND i.state='pending'))
      AND (EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source
          OR i.source IN(SELECT event FROM main_dependencies WHERE execution=x.id))
        OR EXISTS(SELECT 1 FROM plugin_session_redactions WHERE execution=x.id)
        OR EXISTS(SELECT 1 FROM participation_mention_redactions WHERE execution=x.id)
        OR EXISTS(SELECT 1 FROM memory_read_redactions WHERE execution=x.id))";
    let fenced: Vec<String> = sqlx::query_scalar(FENCED).fetch_all(&mut *conn).await?;
    if fenced.is_empty() {
        return Ok(());
    }
    let list = serde_json::to_string(&fenced)?;
    for statement in [
        "UPDATE embedding_items SET state=CASE WHEN EXISTS(SELECT 1 FROM model_attempts a WHERE a.logical=embedding_items.logical)
           THEN 'unknown' ELSE 'released' END WHERE state='pending' AND logical IN(SELECT value FROM json_each(?))",
        "UPDATE embedding_requests SET state='erased' WHERE logical IN(SELECT value FROM json_each(?))",
        "UPDATE executions SET state='held' WHERE id IN(
           SELECT execution FROM embedding_requests WHERE logical IN(SELECT value FROM json_each(?)))",
    ] {
        sqlx::query(statement).bind(&list).execute(&mut *conn).await?;
    }
    Ok(())
}
/// The usage an embedding answer reports, success or refusal: its input count, or null when it
/// reports none. A reported zero stays.
fn usage(response: &Value) -> String {
    let usage = &response["usage"];
    usage["prompt_tokens"]
        .as_u64()
        .or(usage["total_tokens"].as_u64())
        .map_or_else(|| "null".into(), |input| json!({"input":input}).to_string())
}

pub async fn settle(
    conn: &mut SqliteConnection,
    p: &Profile,
    id: &str,
    http: &Outcome,
) -> Result<Value> {
    let row=sqlx::query("SELECT purpose,expected,execution,cache_key,state,privacy_epoch=(SELECT epoch FROM embedding_privacy) AS same_epoch FROM embedding_requests WHERE logical=? AND profile=?").bind(id).bind(p.identity()).fetch_one(&mut *conn).await?;
    let exec: &str = row.try_get("execution")?;
    let attempt = format!("{id}:0");
    let query = row.try_get::<&str, _>("purpose")? == "query";
    let erased = row.try_get::<&str, _>("state")? == "erased";
    let (raw, values) = match http {
        Outcome::Ok(raw) => {
            let value: Value = serde_json::from_str(raw).unwrap_or(Value::Null);
            let usage = usage(&value);
            let receipt = attempt::apply(
                conn,
                &attempt::Action::Response {
                    attempt,
                    body: raw.clone(),
                    intents: "[]".into(),
                    usage,
                },
            )
            .await?;
            // An erasure keeps the answer out of the store, not the vectors of the texts it did not touch.
            let valid = receipt["state"] == "response" || erased;
            let vectors = if valid {
                p.rows(&value, usize::try_from(row.try_get::<i64, _>("expected")?)?)
            } else {
                vec![]
            };
            (valid, vectors)
        }
        Outcome::Rejected(code, raw) => {
            let value: Value = serde_json::from_str(raw).unwrap_or(Value::Null);
            attempt::apply(
                conn,
                &attempt::Action::Rejected {
                    attempt,
                    status: *code,
                    unbilled_before_model: false,
                    body: raw.clone(),
                    usage: usage(&value),
                },
            )
            .await?;
            (false, vec![])
        }
        Outcome::NotSent => {
            attempt::apply(
                conn,
                &attempt::Action::NotSent {
                    attempt,
                    refusal: "connect_failed".into(),
                },
            )
            .await?;
            (false, vec![])
        }
        Outcome::Unknown => {
            attempt::apply(conn, &attempt::Action::Unknown { attempt }).await?;
            (false, vec![])
        }
    };
    if erased && query {
        return Ok(json!({"state":"erased"}));
    }
    let mut stored = 0;
    if query {
        if raw
            && row.get::<bool, _>("same_epoch")
            && let Some(Some(vector)) = values.first()
        {
            let settings = &crate::settings::get().embedding;
            sqlx::query("DELETE FROM temp.embedding_cache WHERE expires<=unixepoch() OR key IN(SELECT key FROM temp.embedding_cache ORDER BY rowid DESC LIMIT -1 OFFSET ?)").bind(settings.cache_entries - 1).execute(&mut *conn).await?;
            sqlx::query("INSERT OR REPLACE INTO temp.embedding_cache VALUES(?,?,unixepoch()+?)")
                .bind(row.get::<&str, _>("cache_key"))
                .bind(serde_json::to_string(vector)?)
                .bind(settings.cache_seconds)
                .execute(&mut *conn)
                .await?;
            stored = 1;
        }
    } else {
        let items=sqlx::query("SELECT ordinal,fact,revision,content_hash,state FROM embedding_items WHERE logical=? ORDER BY ordinal").bind(id).fetch_all(&mut *conn).await?;
        // The answer names each text by its place in the request, and an item keeps that place, the fact and the
        // hash of the text, so an erased request is settled item by item like any other.
        let waiting = if erased { "unknown" } else { "pending" };
        for item in items {
            let i: usize = item.get::<i64, _>("ordinal").try_into()?;
            if item.get::<&str, _>("state") != waiting {
                continue;
            }
            let fact: &str = item.try_get("fact")?;
            let current = sqlx::query(&format!("{SELECT_FACT} AND f.id=?"))
                .bind(fact)
                .fetch_optional(&mut *conn)
                .await?;
            let current = current.filter(|r| {
                r.get::<i64, _>("revision") == item.get::<i64, _>("revision")
                    && digest(
                        document(
                            r.get("kind"),
                            r.get("category"),
                            r.get("fact_key"),
                            r.get("body"),
                            p.max_characters,
                            p.template_version,
                        )
                        .as_bytes(),
                    ) == item.get::<&str, _>("content_hash")
            });
            let next = if current.is_none() {
                "stale"
            } else if let Some(Some(vector)) = values.get(i) {
                let bytes: Vec<u8> = vector.iter().flat_map(|x| x.to_le_bytes()).collect();
                sqlx::query("INSERT INTO fact_vectors VALUES(?,?,'document',?,?,?,?) ON CONFLICT(fact,profile,purpose,content_hash) DO NOTHING")
                        .bind(fact).bind(p.identity()).bind(i64::try_from(p.dimensions)?).bind(item.try_get::<&str,_>("content_hash")?).bind(item.get::<i64,_>("revision")).bind(bytes).execute(&mut *conn).await?;
                stored += 1;
                "stored"
            } else if matches!(http, Outcome::Unknown) {
                "unknown"
            } else if erased && matches!(http, Outcome::NotSent) {
                // What never left may go again by itself; what was refused, when an operator asks.
                "released"
            } else {
                "missing"
            };
            sqlx::query("UPDATE embedding_items SET state=? WHERE logical=? AND ordinal=?")
                .bind(next)
                .bind(id)
                .bind(i64::try_from(i)?)
                .execute(&mut *conn)
                .await?;
        }
    }
    if erased {
        return Ok(json!({"state":"erased","stored":stored}));
    }
    let state = if matches!(http, Outcome::Unknown) {
        "unknown"
    } else if stored == row.get::<i64, _>("expected") {
        "done"
    } else if raw {
        "partial"
    } else {
        "failed"
    };
    sqlx::query("UPDATE embedding_requests SET state=? WHERE logical=?")
        .bind(state)
        .bind(id)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE executions SET state=? WHERE id=?")
        .bind(if state == "done" { "completed" } else { "held" })
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    Ok(
        json!({"logical":id,"state":state,"stored":stored,"vector":if query && stored==1 {values[0].as_ref()}else{None},"profile":p.identity()}),
    )
}
pub async fn init(conn: &mut SqliteConnection) -> Result<Value> {
    // This table and trigger live only on the owner connection, and disappear on shutdown.
    for sql in [
        "CREATE TEMP TABLE embedding_cache(key TEXT PRIMARY KEY,vector TEXT NOT NULL,expires INTEGER NOT NULL)",
        "CREATE TEMP TRIGGER forget_embedding_cache AFTER INSERT ON main.invalidated_sources BEGIN DELETE FROM embedding_cache; END",
        "UPDATE embedding_items SET state='unknown' WHERE state='pending' AND logical IN(SELECT logical FROM model_attempts WHERE state='unknown')",
        "UPDATE embedding_requests SET state='unknown' WHERE state='prepared' AND logical IN(SELECT logical FROM model_attempts WHERE state='unknown')",
    ] {
        sqlx::query(sql).execute(&mut *conn).await?;
    }
    withdraw(conn).await?;
    Ok(Value::Null)
}

pub(super) async fn selected_document(
    conn: &mut SqliteConnection,
    p: &Profile,
    fact: &str,
    revision: i64,
    parent: &str,
) -> Result<Value> {
    let current: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM fact_vectors WHERE fact=? AND revision=? AND profile=?)",
    )
    .bind(fact)
    .bind(revision)
    .bind(p.identity())
    .fetch_one(&mut *conn)
    .await?;
    if current {
        return Ok(json!({"state":"current"}));
    }
    let prior:Option<String>=sqlx::query_scalar("SELECT i.state FROM embedding_items i JOIN embedding_requests j ON j.logical=i.logical WHERE i.fact=? AND i.revision=? AND j.profile=? AND i.state IN('pending','unknown','missing') ORDER BY j.rowid DESC LIMIT 1")
        .bind(fact).bind(revision).bind(p.identity()).fetch_optional(&mut *conn).await?;
    if let Some(state) = prior {
        return Ok(json!({"state":state}));
    }
    let rows = sqlx::query(&format!("{SELECT_FACT} AND f.id=? AND f.revision=?"))
        .bind(fact)
        .bind(revision)
        .fetch_all(&mut *conn)
        .await?;
    if rows.is_empty() {
        return Err("original scoped fact version unavailable".into());
    }
    prepare_documents(conn, p, rows, Some(parent)).await
}
