use super::{Action, Config, quiet};
use crate::{
    Result,
    identity::new_id,
    ingress::{addressed, admit},
    model::chat::Input,
    runtime::execution,
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub async fn window(conn: &mut SqliteConnection, entry: &str) -> Result<i64> {
    Ok(sqlx::query_scalar("INSERT INTO main_windows(conversation,generation) VALUES(?,1) ON CONFLICT(conversation) DO UPDATE SET conversation=excluded.conversation RETURNING generation")
        .bind(entry).fetch_one(conn).await?)
}
/// Whether a subtask begun under this run goes on though its conversation is closed (`effects::handed_on`).
async fn goes_on(conn: &mut SqliteConnection, parent: Option<&str>) -> Result<bool> {
    Ok(match parent {
        Some(parent) => crate::runtime::effects::handed_on(conn, parent)
            .await?
            .is_some(),
        None => false,
    })
}
pub async fn operator(conn: &mut SqliteConnection, config: &Config, cmd: &Action) -> Result<Value> {
    if matches!(cmd,Action::Register{kind,..} if kind=="memory_extract")
        || matches!(cmd,Action::Register{id,..}|Action::Trigger{id,..}|Action::Revoke{id} if id.starts_with("memory-extract:"))
    {
        return Err("extraction origin belongs to its original batch".into());
    }
    if matches!(cmd, Action::Register{id,..}|Action::Trigger{id,..}|Action::Revoke{id} if id.starts_with("schedule-occurrence:"))
    {
        return Err("scheduled occurrence belongs to its original admission".into());
    }
    if matches!(cmd,Action::Register{id,..}|Action::Trigger{id,..}|Action::Revoke{id} if id.starts_with("native-search:") || id.starts_with("external-search:"))
    {
        return Err("reserved search origin".into());
    }
    match cmd {
        Action::Register {
            kind,
            id,
            conversation,
            parent,
        } => {
            if matches!(kind.as_str(), "work" | "child") != parent.is_some() {
                return Err("Work and child bindings require an original parent".into());
            }
            if let Some(parent) = parent {
                // A worker under a paused Work is still told things; its run waits for the resume.
                crate::runtime::effects::authorize_resume(conn, parent).await?;
                let original: String =
                    sqlx::query_scalar("SELECT conversation FROM main_turns WHERE execution=?")
                        .bind(parent)
                        .fetch_one(&mut *conn)
                        .await?;
                if original != *conversation {
                    return Err("parent belongs to another conversation".into());
                }
            }
            let onward = kind == "child" && goes_on(conn, parent.as_deref()).await?;
            sqlx::query_scalar::<_, String>(
                "SELECT id FROM entries WHERE id=? AND (closed_at IS NULL OR ?)",
            )
            .bind(conversation)
            .bind(onward)
            .fetch_one(&mut *conn)
            .await?;
            sqlx::query("INSERT INTO main_origins(ref,kind,conversation,parent) VALUES(?,?,?,?) ON CONFLICT(ref) DO NOTHING")
              .bind(id).bind(kind).bind(conversation).bind(parent).execute(&mut *conn).await?;
            let old: (String, String, Option<String>) =
                sqlx::query_as("SELECT kind,conversation,parent FROM main_origins WHERE ref=?")
                    .bind(id)
                    .fetch_one(&mut *conn)
                    .await?;
            if old != (kind.clone(), conversation.clone(), parent.clone()) {
                return Err("registered origin conflicts".into());
            }
            Ok(json!({"origin":id,"kind":kind,"conversation":conversation}))
        }
        Action::Trigger { id, key, body } => {
            let input: Input = serde_json::from_str(body)?;
            if key.is_empty() || input.text.trim().is_empty() {
                return Err("registered trigger and text required".into());
            }
            if let Some(task) = &input.structured {
                jsonschema::validator_for(&task.schema).map_err(|e| e.to_string())?;
                if task.validation_retries > 2 {
                    return Err("validation retries exceed policy".into());
                }
            }
            let canonical = serde_json::to_string(&input)?;
            let above: Option<String> = sqlx::query_scalar(
                "SELECT parent FROM main_origins WHERE ref=? AND kind='child' AND parent IS NOT NULL",
            )
            .bind(id)
            .fetch_optional(&mut *conn)
            .await?;
            let onward = goes_on(conn, above.as_deref()).await?;
            let row=sqlx::query("SELECT o.conversation,o.parent FROM main_origins o JOIN entries e ON e.id=o.conversation WHERE ref=? AND o.enabled AND (e.closed_at IS NULL OR ?)")
                .bind(id).bind(onward).fetch_one(&mut *conn).await?;
            if let Some(existing) = sqlx::query(
                "SELECT execution,material FROM main_turns WHERE origin=? AND occurrence=?",
            )
            .bind(id)
            .bind(key)
            .fetch_optional(&mut *conn)
            .await?
            {
                if existing
                    .try_get::<Option<String>, _>("material")?
                    .as_deref()
                    != Some(&canonical)
                {
                    return Err("internal occurrence conflicts or is erased".into());
                }
                return Ok(json!({"execution":existing.try_get::<String,_>("execution")?}));
            }
            let entry: String = row.try_get("conversation")?;
            let generation = window(conn, &entry).await?;
            let exec = new_id(conn).await?;
            sqlx::query("INSERT INTO executions(id,state,origin) VALUES(?,'pending',?)")
                .bind(&exec)
                .bind(id)
                .execute(&mut *conn)
                .await?;
            sqlx::query("INSERT INTO main_turns(execution,conversation,window,origin,occurrence,material,ready_after) VALUES(?,?,?,?,?,?,0)")
                .bind(&exec).bind(entry).bind(generation).bind(id).bind(key).bind(canonical).execute(&mut *conn).await?;
            if let Some(parent) = row.try_get::<Option<String>, _>("parent")? {
                crate::runtime::effects::authorize_resume(conn, &parent).await?;
                sqlx::query("INSERT INTO budget_members(execution,root) SELECT ?,root FROM budget_members WHERE execution=?")
                    .bind(&exec).bind(&parent).execute(&mut *conn).await?;
                sqlx::query("INSERT INTO main_dependencies(execution,event) SELECT ?,event FROM main_dependencies WHERE execution=?")
                    .bind(&exec).bind(&parent).execute(&mut *conn).await?;
            } else {
                execution::root(
                    conn,
                    &exec,
                    config.root_slots,
                    config.max_input_units,
                    config.root_tool_calls,
                )
                .await?;
            }
            Ok(json!({"execution":exec}))
        }
        Action::Revoke { id } => {
            sqlx::query_scalar::<_, String>(
                "UPDATE main_origins SET enabled=0 WHERE ref=? RETURNING ref",
            )
            .bind(id)
            .fetch_one(conn)
            .await?;
            Ok(json!({"origin":id,"enabled":false}))
        }
        Action::ProactiveRoute { person, entry } => {
            super::watchdog::configure(conn, person, entry.as_deref()).await
        }
        Action::Inspect { execution } => inspect(conn, execution).await,
    }
}

pub async fn inspect(conn: &mut SqliteConnection, id: &str) -> Result<Value> {
    let r=sqlx::query("SELECT x.source,x.origin,x.original_actor,x.state,x.cancelled,t.window,t.conversation,t.result,t.diagnostic,
      b.root,coalesce(o.kind,'human') AS kind FROM executions x JOIN main_turns t ON t.execution=x.id
      JOIN budget_members b ON b.execution=x.id LEFT JOIN main_origins o ON o.ref=x.origin WHERE x.id=?")
        .bind(id).fetch_one(&mut *conn).await?;
    let actor = r
        .try_get::<Option<String>, _>("original_actor")?
        .or(r.try_get("origin")?)
        .ok_or("missing origin")?;
    crate::runtime::effects::authorize(conn, id, &actor, false).await?;
    let activations: Vec<(String, String)> = sqlx::query_as(
        "SELECT id,profile_contract FROM activations WHERE execution=? ORDER BY rowid",
    )
    .bind(id)
    .fetch_all(&mut *conn)
    .await?;
    let inputs: Vec<i64> =
        sqlx::query_scalar("SELECT event FROM main_inputs WHERE execution=? ORDER BY event")
            .bind(id)
            .fetch_all(&mut *conn)
            .await?;
    let receipts:Vec<(String,String,Option<String>)>=sqlx::query_as("SELECT a.id,a.state,a.diagnostic FROM model_attempts a JOIN model_requests r ON r.id=a.logical
      JOIN activations v ON v.id=r.activation WHERE v.execution=? ORDER BY r.ordinal,a.ordinal").bind(id).fetch_all(&mut *conn).await?;
    let revision: Option<String> =
        sqlx::query_scalar("SELECT revision FROM execution_tool_views WHERE execution=?")
            .bind(id)
            .fetch_optional(&mut *conn)
            .await?;
    Ok(
        json!({"execution":id,"source":r.try_get::<Option<i64>,_>("source")?,"origin":actor,"kind":r.try_get::<String,_>("kind")?,
      "conversation":r.try_get::<String,_>("conversation")?,"window":r.try_get::<i64,_>("window")?,"state":r.try_get::<String,_>("state")?,
      "cancelled":r.try_get::<bool,_>("cancelled")?,"root":r.try_get::<String,_>("root")?,"attempts":receipts,"activations":activations,"inputs":inputs,
      "result":r.try_get::<Option<String>,_>("result")?.as_deref().map(serde_json::from_str::<Value>).transpose()?,
      "diagnostic":r.try_get::<Option<String>,_>("diagnostic")?,"tool_contract":"main-chat-v1","tool_revision":revision}),
    )
}

pub fn human_text(envelope: &str) -> Result<String> {
    let v: Value = serde_json::from_str(envelope)?;
    Ok(v["text"].as_str().map(str::to_owned).unwrap_or_else(|| {
        v["segments"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|s| s["text"].as_str())
            .collect()
    }))
}

pub async fn admit_human(
    conn: &mut SqliteConnection,
    cfg: &Config,
    event: i64,
    now: i64,
) -> Result<()> {
    let row=sqlx::query("SELECT e.entry_id,e.raw_actor,e.envelope,c.scope FROM events e JOIN entries c ON c.id=e.entry_id WHERE e.id=? AND c.closed_at IS NULL")
        .bind(event).fetch_one(&mut *conn).await?;
    let (entry, actor): (String, String) = (row.try_get("entry_id")?, row.try_get("raw_actor")?);
    let envelope: String = row.try_get("envelope")?;
    // The messages and the session commands of a conversation take effect in their order.
    if crate::commands::stopping(conn, &entry, event).await? {
        return Ok(());
    }
    let over = crate::commands::over(conn, &entry, event).await?;
    // Which of the session commands it is, when it was read as one.
    let session = match serde_json::from_str(&envelope) {
        Ok(frame) => {
            let reading = crate::ingress::reading::of(conn, event, &frame).await?;
            Some(reading.text).filter(|_| reading.session)
        }
        Err(_) => Some(human_text(&envelope)?),
    };
    let generation = window(conn, &entry).await?;
    // The ingress claim revalidates original actor and route after any concurrent assignment change.
    match session.as_deref().and_then(crate::commands::session) {
        Some(crate::commands::Session::New) => {
            let proof = admit::claim(conn, event).await?;
            let execution = proof["execution"].as_str().ok_or("missing execution")?;
            // A group's window is everyone's, so only an administrator resets it.
            let permitted: bool = sqlx::query_scalar("SELECT ?1='private' OR EXISTS(SELECT 1 FROM persons p JOIN persons r ON r.id=coalesce(p.current_root,p.id) WHERE p.id=?2 AND p.enabled AND r.enabled AND r.admin)")
                .bind(row.try_get::<&str, _>("scope")?).bind(&actor).fetch_one(&mut *conn).await?;
            if permitted {
                let generation: i64 = sqlx::query_scalar("UPDATE main_windows SET generation=generation+1 WHERE conversation=? RETURNING generation")
                    .bind(&entry).fetch_one(&mut *conn).await?;
                sqlx::query(
                    "INSERT INTO main_controls(event,command,generation) VALUES(?,'/ai new',?)",
                )
                .bind(event)
                .bind(generation)
                .execute(&mut *conn)
                .await?;
                crate::commands::wishes::leave(conn, &entry, generation).await?;
                crate::work::management::stop_open(
                    conn,
                    &entry,
                    Some(event),
                    &format!("chat-new:{event}"),
                )
                .await?;
            }
            let text = if permitted {
                "已为当前会话开始新的历史窗口；永久聊天账本和长期记忆仍然保留。"
            } else {
                crate::commands::GROUP_SESSION
            };
            crate::commands::reply(conn, event, execution, &actor, text).await?;
            sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
                .bind(execution)
                .execute(conn)
                .await?;
            return Ok(());
        }
        _ if over => {
            admit::claim(conn, event).await?;
            sqlx::query("UPDATE executions SET cancelled=1,state='held' WHERE source=?")
                .bind(event)
                .execute(conn)
                .await?;
            return Ok(());
        }
        Some(crate::commands::Session::Compact(focus)) => {
            crate::context::compact_public::job::manual(conn, cfg, event, &focus).await?;
            return Ok(());
        }
        None => {}
    }
    if crate::work::wait::route_event(conn, event).await? {
        return Ok(());
    }
    let group = row.try_get::<&str, _>("scope")? == "group";
    if !group {
        super::watchdog::supersede(conn, &entry).await?;
    }
    let quiet = crate::settings::stored::of_entry(conn, &entry)
        .await?
        .conversation
        .quiet_ms;
    let waits = (group && quiet > 0).then_some(quiet);
    let asked = group && addressed::stored(conn, &envelope).await?;
    if waits.is_some() {
        // Found meant for Yuki only after a later message began to wait: that one speaks for the group's talk.
        if !asked && quiet::passed(conn, &entry, event).await? {
            admit::claim(conn, event).await?;
            sqlx::query("UPDATE executions SET cancelled=1,state='held' WHERE source=?")
                .bind(event)
                .execute(conn)
                .await?;
            return Ok(());
        }
        quiet::supersede(conn, &entry, &actor).await?;
    }
    let previous = format!("SELECT x.id,x.state,x.work_id,t.ready_after,{} AS crossed
      FROM main_turns t JOIN executions x ON x.id=t.execution WHERE x.original_actor=? AND t.conversation=? AND t.window=?
        AND x.state IN ('pending','running') AND NOT x.cancelled
        AND NOT EXISTS(SELECT 1 FROM work_held h WHERE h.work=x.work_id) ORDER BY t.rowid DESC LIMIT 1", quiet::CROSSED);
    let previous = sqlx::query(&previous)
        .bind(&actor)
        .bind(&entry)
        .bind(generation)
        .fetch_optional(&mut *conn)
        .await?;
    let mut target = None;
    if let Some(p) = previous {
        let id: String = p.try_get("id")?;
        let state: String = p.try_get("state")?;
        if state == "pending" && now <= p.try_get::<i64, _>("ready_after")? {
            target = Some(id);
        } else if state == "running"
            && asked
            && p.try_get::<Option<String>, _>("work_id")?.is_some()
        {
            // In a group a person speaks into their own running Work by speaking to the Bot (upstream
            // `stage_work_input`). Open talk joins a turn where it next asks the model: `observed::join`.
            target = Some(id);
        } else if state == "running" && !group {
            if p.try_get::<Option<String>, _>("work_id")?.is_some()
                || p.try_get::<bool, _>("crossed")?
            {
                // A Work waiting out an outage is asked at once when its person says something.
                sqlx::query(
                    "UPDATE main_turns SET ready_after=min(ready_after,?) WHERE execution=?",
                )
                .bind(now)
                .bind(&id)
                .execute(&mut *conn)
                .await?;
                target = Some(id);
            } else {
                sqlx::query("UPDATE executions SET cancelled=1,state='held' WHERE id=?")
                    .bind(id)
                    .execute(&mut *conn)
                    .await?;
            }
        }
    }
    let fresh = target.is_none();
    let target = if let Some(target) = target {
        // A batched event is still authorized independently. No separate execution is minted.
        admit::validate_claim(conn, event).await?;
        target
    } else {
        let claim = admit::claim(conn, event).await?;
        let exec = claim["execution"].as_str().ok_or("missing execution")?;
        sqlx::query(
            "INSERT INTO main_turns(execution,conversation,window,ready_after) VALUES(?,?,?,?)",
        )
        .bind(exec)
        .bind(entry)
        .bind(generation)
        .bind(now + cfg.merge_ms)
        .execute(&mut *conn)
        .await?;
        execution::root(
            conn,
            exec,
            cfg.root_slots,
            cfg.max_input_units,
            cfg.root_tool_calls,
        )
        .await?;
        exec.to_string()
    };
    if let Some(pause) = waits {
        quiet::wait(conn, &target, fresh, asked, now + pause, now + cfg.merge_ms).await?;
    }
    sqlx::query("INSERT INTO main_inputs(event,execution) VALUES(?,?)")
        .bind(event)
        .bind(&target)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT INTO main_dependencies(execution,event) VALUES(?,?)")
        .bind(&target)
        .bind(event)
        .execute(&mut *conn)
        .await?;
    // The message has its own turn, and a Work that waits for one sees it.
    crate::work::wait::deliver(conn, event).await
}
