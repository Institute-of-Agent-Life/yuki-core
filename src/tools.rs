pub mod batch;
pub(crate) mod budget;
pub mod contract;
pub mod copy;
pub mod lower;
pub mod registry;
pub mod results;
pub mod transient;
use crate::{
    Result, history,
    runtime::effects,
    store::{Mutation, Store},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub struct Change {
    exec: String,
    actor: String,
    op: String,
    prepared: std::result::Result<Value, Value>,
    artifact_version: Option<String>,
}

pub(crate) async fn settle(
    store: &Store,
    exec: &str,
    actor: &str,
    op: &str,
    value: Result<Value>,
) -> Result<()> {
    store
        .write(Mutation::Tool(Box::new(Change {
            exec: exec.into(),
            actor: actor.into(),
            op: op.into(),
            prepared: value.map_err(|e| failure(&*e)),
            artifact_version: None,
        })))
        .await?;
    Ok(())
}
/// A refusal keeps its code and sentence; any other error is its text.
fn failure(error: &(dyn std::error::Error + 'static)) -> Value {
    match error.downcast_ref::<contract::Refusal>() {
        Some(refusal) => refusal.result(),
        None => json!({"error":error.to_string()}),
    }
}
/// Record a refusal decided before dispatch: the intent fails, nothing ran.
pub(crate) async fn refuse(
    store: &Store,
    exec: &str,
    actor: &str,
    op: &str,
    refusal: &contract::Refusal,
) -> Result<()> {
    refuse_receipt(store, exec, actor, op, refusal).await?;
    Ok(())
}
pub(crate) async fn refuse_receipt(
    store: &Store,
    exec: &str,
    actor: &str,
    op: &str,
    refusal: &contract::Refusal,
) -> Result<Value> {
    store
        .write(Mutation::Tool(Box::new(Change {
            exec: exec.into(),
            op: op.into(),
            actor: actor.into(),
            prepared: Err(refusal.result()),
            artifact_version: None,
        })))
        .await
}
pub async fn reject(
    store: &Store,
    exec: &str,
    actor: &str,
    op: &str,
    reason: String,
) -> Result<()> {
    reject_receipt(store, exec, actor, op, reason).await?;
    Ok(())
}

/// Return the writer's actual receipt: only an unclaimed intent may become a refusal.
pub(crate) async fn reject_receipt(
    store: &Store,
    exec: &str,
    actor: &str,
    op: &str,
    reason: String,
) -> Result<Value> {
    store
        .write(Mutation::Tool(Box::new(Change {
            exec: exec.into(),
            op: op.into(),
            actor: actor.into(),
            prepared: Err(json!({"error":reason})),
            artifact_version: None,
        })))
        .await
}
/// Run one of the core's own read tools: set_short_note's check, get_members, find_contacts or
/// read_result. The writer publishes the result after rechecking it.
pub async fn perform(
    store: &Store,
    exec: &str,
    actor: &str,
    op: &str,
    request: lower::Request,
) -> Result<()> {
    let mut tx = store.readers().begin().await?;
    effects::authorize(&mut tx, exec, actor, true).await?;
    let initial = effects::receipt(&mut tx, exec, op).await?;
    if initial["state"] != "intent" {
        return Ok(());
    }
    let cfg=sqlx::query("SELECT v.page_budget,m.body FROM execution_tool_views v JOIN tool_manifests m USING(revision) WHERE v.execution=?")
        .bind(exec).fetch_one(&mut *tx).await?;
    let manifest = registry::frozen(cfg.try_get("body")?)?;
    let target: String =
        sqlx::query_scalar("SELECT target FROM operations WHERE namespace=? AND operation_id=?")
            .bind(exec)
            .bind(op)
            .fetch_one(&mut *tx)
            .await?;
    let tool = manifest
        .get(&target)
        .ok_or("tool absent from original execution")?;
    let budget = usize::try_from(cfg.try_get::<i64, _>("page_budget")?)?;
    // A cached page lacks the version required by the writer. Each read_result must
    // reauthorize the handle and bind its own image observations to that version.
    let cached = if tool.cacheable && !matches!(request, lower::Request::ReadResult(_)) {
        sqlx::query_scalar::<_,String>("SELECT first.result FROM operations first JOIN operations current ON current.namespace=first.namespace AND current.operation_id=? WHERE first.namespace=? AND first.target=current.target AND first.payload=current.payload AND first.state='confirmed' AND first.rowid<current.rowid ORDER BY first.rowid LIMIT 1")
            .bind(op).bind(exec).fetch_optional(&mut *tx).await?
    } else {
        None
    };
    let mut artifact_version = None;
    let managed = match &request {
        lower::Request::Manage(line) => Some(line.clone()),
        _ => None,
    };
    let result = if let Some(original) = cached {
        Ok(serde_json::from_str(&original)?)
    } else {
        match request {
            lower::Request::Status | lower::Request::ShortNote(_) => Ok(Value::Null),
            lower::Request::Members(q) => {
                history::query::members::read(&mut tx, exec, actor, &q, false).await
            }
            lower::Request::Contacts(q) => {
                history::query::contacts::find_contacts(&mut tx, exec, actor, q).await
            }
            lower::Request::Manage(line) => {
                // A fetch or the secret file must not hold a reader's snapshot.
                drop(tx);
                crate::commands::model::prepare(store, (exec, actor, op), &line)
                    .await
                    .map_err(crate::commands::model::shown)
            }
            lower::Request::ReadResult(read) => {
                // Release the SQLite reader before CPU-heavy JSON decoding. Publication
                // resolves the original handle and both readers again after this await.
                let args = read.selection();
                let input = results::load(&mut tx, exec, actor, &args).await;
                drop(tx);
                match input {
                    Ok(snapshot) => {
                        artifact_version = Some(snapshot.hash.clone());
                        let mut shell = initial;
                        shell["state"] = json!("confirmed");
                        let overhead = shell.to_string().chars().count().saturating_sub(4);
                        let page = tokio::task::spawn_blocking(move || {
                            snapshot.page(&args, budget.saturating_sub(overhead))
                        })
                        .await??;
                        match page["error_code"].as_str() {
                            // A place that is not there is a refusal, not a page.
                            Some(code) => {
                                let detail = page["detail"].as_str().unwrap_or_default();
                                let mut refusal = contract::Refusal::new(code, detail);
                                if let Some(facts) = page.as_object() {
                                    let mut facts = facts.clone();
                                    facts.remove("error_code");
                                    facts.remove("detail");
                                    refusal.choices = Value::Object(facts);
                                }
                                Err(refusal.into())
                            }
                            None => Ok(page),
                        }
                    }
                    Err(e) => Err(e),
                }
            }
            _ => return Err("not a core read tool".into()),
        }
    };
    store
        .write(Mutation::Tool(Box::new(Change {
            exec: exec.into(),
            op: op.into(),
            actor: actor.into(),
            prepared: result.map_err(|e| failure(&*e)),
            artifact_version,
        })))
        .await?;
    if let Some(line) = managed {
        crate::commands::model::settled(store, &line).await?;
    }
    Ok(())
}

pub async fn apply(conn: &mut SqliteConnection, call: &Change) -> Result<Value> {
    let Change {
        exec,
        actor,
        op,
        prepared,
        artifact_version,
    } = call;
    finish_guarded(
        conn,
        exec,
        actor,
        op,
        prepared.clone(),
        artifact_version.as_deref(),
    )
    .await
}

pub(crate) async fn finish_guarded(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    op: &str,
    prepared: std::result::Result<Value, Value>,
    artifact_version: Option<&str>,
) -> Result<Value> {
    effects::authorize(conn, exec, actor, true).await?;
    let row = sqlx::query(
        "SELECT action,target,payload,state FROM operations WHERE namespace=? AND operation_id=?",
    )
    .bind(exec)
    .bind(op)
    .fetch_one(&mut *conn)
    .await?;
    if row.try_get::<String, _>("state")? != "intent" {
        return effects::receipt(conn, exec, op).await;
    }
    // A local get or put is only ever refused here: v63 paid for it under a retired name.
    if row.try_get::<String, _>("action")? != "external" && prepared.is_ok() {
        return Err("a local operation settles here only as a refusal".into());
    }
    let target: String = row.try_get("target")?;
    let mut output = prepared;
    if let Ok(read) = output.clone() {
        let text = |e: Box<dyn std::error::Error + Send + Sync>| json!({"error":e.to_string()});
        match lower::stored(&target, row.try_get("payload")?)? {
            lower::Request::SearchMemory(q) => {
                output = crate::memory::search_tool::confirm(conn, exec, actor, &q, &read)
                    .await
                    .map_err(text);
            }
            lower::Request::Status => {
                // Reaching this point requires a live reader and an authorized writer.
                let running: i64 = sqlx::query_scalar(
                    "SELECT count(*) FROM host_installations WHERE enabled AND online",
                )
                .fetch_one(&mut *conn)
                .await?;
                output = Ok(json!({"ready":true,"running_plugins":running}));
            }
            lower::Request::Manage(line) => {
                sqlx::query("SAVEPOINT management")
                    .execute(&mut *conn)
                    .await?;
                let done =
                    crate::commands::model::execute(conn, (exec, actor, op), &line, &read).await;
                if done.is_err() {
                    // A refused command leaves nothing behind.
                    sqlx::query("ROLLBACK TO management")
                        .execute(&mut *conn)
                        .await?;
                }
                sqlx::query("RELEASE management")
                    .execute(&mut *conn)
                    .await?;
                output = done.map_err(|e| failure(&*crate::commands::model::shown(e)));
            }
            lower::Request::ShortNote(note) => {
                output = Ok(transient::update(conn, exec, &note, transient::now()?).await?);
            }
            lower::Request::Members(q) => {
                output = history::query::members::read(conn, exec, actor, &q, true)
                    .await
                    .map_err(text);
            }
            lower::Request::Contacts(q) => {
                output = history::query::contacts::find_contacts(conn, exec, actor, q)
                    .await
                    .map_err(text);
                if let Ok(value) = &output {
                    history::query::contacts::bind_sources(conn, exec, actor, value).await?;
                }
            }
            lower::Request::ReadResult(r) => {
                match results::authorize(
                    conn,
                    exec,
                    actor,
                    &r.handle,
                    artifact_version.ok_or("missing artifact read version")?,
                )
                .await
                {
                    Err(_) => output = Err(json!({"error":"artifact unavailable"})),
                    Ok(producer) => {
                        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,id FROM events WHERE id IN (SELECT source FROM executions WHERE id=?2 UNION SELECT event FROM main_dependencies WHERE execution=?2)").bind(exec).bind(producer).execute(&mut *conn).await?;
                        // The images the stored result showed are shown again to the request
                        // this read feeds, bound here where its handle and version were checked.
                        sqlx::query("INSERT OR IGNORE INTO result_image_reads SELECT ?1,?2,p.handle,p.ordinal FROM tool_artifacts a JOIN host_calls h ON h.execution=a.execution AND h.operation=a.operation JOIN host_media_presentations p ON p.handle=h.handle AND p.status='ready' WHERE a.handle=?3 AND a.version=?4 AND a.body IS NOT NULL")
                            .bind(exec).bind(op).bind(&r.handle).bind(artifact_version).execute(&mut *conn).await?;
                    }
                }
            }
            _ => return Err("not a core read tool".into()),
        }
    }
    if output.is_err() && target == "yuki" {
        // A refused command may be refused for what its text holds.
        let kept = crate::commands::model::refused_call(row.try_get("payload")?);
        sqlx::query("UPDATE operations SET payload=? WHERE namespace=? AND operation_id=?")
            .bind(kept.to_string())
            .bind(exec)
            .bind(op)
            .execute(&mut *conn)
            .await?;
    }
    let (state, result) = match output {
        Ok(v) => ("confirmed", v),
        Err(v) => ("failed", v),
    };
    sqlx::query("UPDATE operations SET state=?,result=? WHERE namespace=? AND operation_id=?")
        .bind(state)
        .bind(result.to_string())
        .bind(exec)
        .bind(op)
        .execute(&mut *conn)
        .await?;
    effects::receipt(conn, exec, op).await
}

#[derive(clap::Subcommand, serde::Serialize, serde::Deserialize)]
#[serde(tag = "method", rename_all = "snake_case", deny_unknown_fields)]
pub enum Action {
    Views {
        execution: String,
        actor: String,
    },
    ReadArtifact {
        execution: String,
        actor: String,
        args: String,
    },
}
pub async fn invoke(store: &Store, action: Action) -> Result<Value> {
    match action {
        Action::Views { execution, actor } => {
            let mut tx = store.readers().begin().await?;
            effects::authorize(&mut tx, &execution, &actor, false).await?;
            let (body,revision):(String,String)=sqlx::query_as("SELECT m.body,v.revision FROM execution_tool_views v JOIN tool_manifests m USING(revision) WHERE execution=?").bind(&execution).fetch_one(&mut *tx).await?;
            let m = registry::frozen(&body)?;
            Ok(json!({"revision":revision,"executable":m,"direct":m.declarations()}))
        }
        Action::ReadArtifact {
            execution,
            actor,
            args,
        } => {
            let params: Value = serde_json::from_str(&args)?;
            if !jsonschema::validator_for(&results::operator_schema())?.is_valid(&params) {
                return Err("invalid artifact request".into());
            }
            let mut tx = store.readers().begin().await?;
            let snapshot = results::load(&mut tx, &execution, &actor, &params).await?;
            let version = snapshot.hash.clone();
            let budget: i64 = sqlx::query_scalar(
                "SELECT page_budget FROM execution_tool_views WHERE execution=?",
            )
            .bind(&execution)
            .fetch_optional(&mut *tx)
            .await?
            .unwrap_or(results::DEFAULT_PAGE as i64);
            drop(tx);
            let selection = params.clone();
            let result =
                tokio::task::spawn_blocking(move || snapshot.page(&selection, budget as usize))
                    .await??;
            let mut final_read = store.readers().begin().await?;
            results::authorize(
                &mut final_read,
                &execution,
                &actor,
                params["handle"].as_str().unwrap(),
                &version,
            )
            .await?;
            Ok(result)
        }
    }
}
