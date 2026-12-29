//! A read-only reader of v4 Work data, decoded by the Alembic revision it was written under. It
//! never writes the source: the full import belongs to the importer that copies it.
use crate::Result;
use serde_json::{Value, json};
use sqlx::sqlite::SqliteConnectOptions;
use sqlx::{ConnectOptions, Row, SqliteConnection};
use std::collections::BTreeMap;
use std::path::Path;

/// v4 0156 is the baseline; A1 ends at 0171.
const OLDEST: u32 = 156;
const NEWEST: u32 = 171;

fn state(v4: &str) -> &'static str {
    match v4 {
        "queued" => "queued",
        "running" | "waiting_external" | "suspended" => "active",
        "waiting_user" => "need_input",
        "completed" => "completed",
        "failed" => "failed",
        "cancelled" => "cancelled",
        // Anything v4 never named stays unknown: it is never read as failed.
        _ => "unknown",
    }
}
fn outcome(result: Option<&str>, detached: bool) -> &'static str {
    let Some(result) = result else {
        return if detached { "detached" } else { "in_flight" };
    };
    match serde_json::from_str::<Value>(result)
        .ok()
        .as_ref()
        .and_then(|v| v["status"].as_str())
    {
        Some("accepted") => "accepted",
        Some("running") => "running",
        Some("completed" | "succeeded") => "completed",
        Some("failed" | "rejected") => "failed",
        Some("cancelled") => "cancelled",
        _ => "unknown",
    }
}
/// The actions by which a Work drives a native session. A watch only looks at it; a cancel, a detach
/// or a get acts on what another action started: none of them makes an owner.
const OWNING: [&str; 4] = ["prompt", "queue", "steer", "respond"];
/// Whether an operation's stored receipt shows the device admitted it.
fn admitted(result: Option<&str>) -> bool {
    result
        .and_then(|r| serde_json::from_str::<Value>(r).ok())
        .is_some_and(|v| {
            v["admitted"] == true
                || matches!(
                    v["status"].as_str(),
                    Some("accepted" | "running" | "completed" | "succeeded")
                )
        })
}
async fn columns(conn: &mut SqliteConnection, table: &str) -> Result<Vec<String>> {
    Ok(sqlx::query_scalar("SELECT name FROM pragma_table_info(?)")
        .bind(table)
        .fetch_all(conn)
        .await?)
}

pub async fn inspect(source: &Path) -> Result<Value> {
    let mut conn = SqliteConnectOptions::new()
        .filename(source)
        .read_only(true)
        .connect()
        .await?;
    let revision: String = sqlx::query_scalar("SELECT version_num FROM alembic_version")
        .fetch_one(&mut conn)
        .await?;
    let number: u32 = revision
        .parse()
        .map_err(|_| format!("unsupported v4 revision {revision}"))?;
    if !(OLDEST..=NEWEST).contains(&number) {
        return Err(format!(
            "unsupported v4 revision {revision}: this reader decodes 0156 through 0171"
        )
        .into());
    }
    let executor = number >= 159
        && columns(&mut conn, "runtime_subagents")
            .await?
            .iter()
            .any(|c| c == "executor_json");
    let rows = sqlx::query(&format!(
        "SELECT w.id,w.parent_work_id,w.state,s.work_id IS NOT NULL AS worker,{} AS executor FROM runtime_work w LEFT JOIN runtime_subagents s ON s.work_id=w.id ORDER BY w.id",
        if executor { "s.executor_json" } else { "NULL" }
    ))
    .fetch_all(&mut conn)
    .await?;
    let mut works = Vec::new();
    for r in &rows {
        let facts: Option<String> = r.try_get("executor")?;
        works.push(json!({"id":r.try_get::<String,_>("id")?,"parent":r.try_get::<Option<String>,_>("parent_work_id")?,
            "state":state(r.try_get("state")?),"v4_state":r.try_get::<String,_>("state")?,"worker":r.try_get::<bool,_>("worker")?,
            "executor":facts.as_deref().map(serde_json::from_str::<Value>).transpose()?}));
    }
    // Before 0158 nothing released a closed Work's refs; read them as 0158 left them.
    let refs = sqlx::query(&format!(
        "SELECT r.work_id,r.sha256 FROM runtime_protocol_refs r JOIN runtime_work w ON w.id=r.work_id WHERE {} ORDER BY r.work_id,r.sha256",
        if number < 158 {
            "NOT (w.state='cancelled' OR (w.state='completed' AND NOT EXISTS(SELECT 1 FROM runtime_subagents s WHERE s.work_id=w.id)))"
        } else {
            "1"
        }
    ))
    .fetch_all(&mut conn)
    .await?;
    let protocol_refs: Vec<Value> = refs
        .iter()
        .map(|r| Ok(json!({"work":r.try_get::<String,_>("work_id")?,"object":r.try_get::<String,_>("sha256")?})))
        .collect::<Result<_>>()?;
    // 0159 copied each event's session out of its payload; before it, the payload is the record.
    let session_column = number >= 159
        && columns(&mut conn, "external_agent_events")
            .await?
            .iter()
            .any(|c| c == "native_session_id");
    let rows = sqlx::query(&format!(
        "SELECT id,operation_id,kind,{} AS native_session FROM external_agent_events ORDER BY id",
        if session_column {
            "native_session_id"
        } else {
            "json_extract(payload_json,'$.session_id')"
        }
    ))
    .fetch_all(&mut conn)
    .await?;
    let events: Vec<Value> = rows
        .iter()
        .map(|r| Ok(json!({"id":r.try_get::<i64,_>("id")?,"operation":r.try_get::<Option<String>,_>("operation_id")?,
            "kind":r.try_get::<String,_>("kind")?,"native_session":r.try_get::<Option<String>,_>("native_session")?})))
        .collect::<Result<_>>()?;
    // Every record's relationship: its executor facts from 0159, or, before, what its operations
    // were (a watch only observes). The pinned producer writes no takeover action: a takeover is a
    // record whose executor says so.
    let relationships: BTreeMap<String, (String, Option<String>)> = works
        .iter()
        .filter_map(|w| {
            let id = w["id"].as_str()?.to_owned();
            let facts = &w["executor"];
            let relationship = facts["relationship"].as_str()?.to_owned();
            Some((
                id,
                (
                    relationship,
                    facts["session_id"].as_str().map(str::to_owned),
                ),
            ))
        })
        .collect();
    let live: BTreeMap<String, bool> = works
        .iter()
        .filter_map(|w| {
            Some((
                w["id"].as_str()?.to_owned(),
                !matches!(w["state"].as_str()?, "completed" | "failed" | "cancelled"),
            ))
        })
        .collect();
    let rows = sqlx::query("SELECT id,work_id,session_id,action,result_json,detached_at FROM external_agent_operations ORDER BY created_at,id")
        .fetch_all(&mut conn)
        .await?;
    let mut operations = Vec::new();
    // session -> candidate owners in the order their owning operations first touched it, and whether
    // the device admitted one of them there.
    let mut sessions: BTreeMap<String, Vec<(String, bool)>> = BTreeMap::new();
    let mut touch = |session: &str, work: &str, confirmed: bool| {
        let owners = sessions.entry(session.to_owned()).or_default();
        match owners.iter_mut().find(|(w, _)| w == work) {
            Some(owner) => owner.1 |= confirmed,
            None => owners.push((work.to_owned(), confirmed)),
        }
    };
    let mut actions: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for r in &rows {
        let detached = r.try_get::<Option<String>, _>("detached_at")?.is_some();
        let result: Option<String> = r.try_get("result_json")?;
        let outcome = outcome(result.as_deref(), detached);
        let work: Option<String> = r.try_get("work_id")?;
        let action: String = r.try_get("action")?;
        let session: Option<String> = r.try_get("session_id")?;
        if let (Some(session), Some(work)) = (&session, &work) {
            if OWNING.contains(&action.as_str()) {
                touch(session, work, admitted(result.as_deref()));
            }
            actions
                .entry(work.clone())
                .or_default()
                .push(action.clone());
        }
        operations.push(json!({"id":r.try_get::<String,_>("id")?,"work":work,"session":session,"action":action,"outcome":outcome}));
    }
    // A record whose executor names a session it never operated on still owns it.
    for (work, (_, session)) in &relationships {
        if let Some(session) = session {
            touch(session, work, false);
        }
    }
    // Before 0159 a record that drove its session delegated it; one that only watched observed it.
    let relationship = |work: &str| -> &str {
        match relationships.get(work) {
            Some((relationship, _)) => relationship,
            None if actions
                .get(work)
                .is_some_and(|a| a.iter().any(|a| OWNING.contains(&a.as_str()))) =>
            {
                "delegate"
            }
            None => "observe",
        }
    };
    // A session belongs to a live record that owns it (a delegation or a takeover); an operation's
    // outcome never takes it away. Only a takeover the device admitted holds it before the record it
    // took the session from; otherwise its original owner keeps it, whichever touched it first.
    let native_sessions: Vec<Value> = sessions
        .into_iter()
        .filter_map(|(session, owners)| {
            let owning: Vec<&(String, bool)> = owners
                .iter()
                .filter(|(w, _)| {
                    live.get(w).copied().unwrap_or(false) && relationship(w) != "observe"
                })
                .collect();
            let proven = owning
                .iter()
                .find(|(w, confirmed)| *confirmed && relationship(w) == "takeover");
            let original = owning.iter().find(|(w, _)| relationship(w) != "takeover");
            let (owner, _) = proven.or(original).or(owning.first())?;
            Some(json!({"session":session,"owner":owner,"proven_takeover":proven.is_some()}))
        })
        .collect();
    Ok(
        json!({"revision":revision,"works":works,"protocol_refs":protocol_refs,"events":events,
        "operations":operations,"native_sessions":native_sessions}),
    )
}
