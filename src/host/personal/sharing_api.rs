//! Client 21 instance grants and scoped, turn-bound delegation controls.
use super::{
    Command, client21,
    credentials::{self, Principal, Purpose},
    grants, http, receipts, work,
};
use crate::{
    Result,
    identity::new_id,
    store::Store,
    work::{Scope, delegation, personal},
};
use axum::{
    Json, Router,
    extract::{Path, Query, State},
    http::HeaderMap,
    response::Response,
    routing::{get, post},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection, sqlite::SqliteRow};

pub(crate) enum Action {
    Overview,
    Requests,
    Delegations(String),
    Steps(String, Option<String>, i64),
    Cancel(String, String),
    Publish(Value),
    Revoke(String, Value),
    Stop(String, Value),
    Answer(Option<String>, String, Value),
}

async fn run(s: Store, h: HeaderMap, action: Action) -> Response {
    http::reply(
        http::action(&s, &h, Purpose::Chat, Command::Sharing(action)).await,
        true,
    )
}

#[derive(Deserialize)]
struct Page {
    group: Option<String>,
    after: Option<String>,
    limit: Option<i64>,
}

pub(super) fn router() -> Router<Store> {
    Router::new()
        .route(
            "/client/v1/agent-shares",
            get(|State(s), h| run(s, h, Action::Overview))
                .post(|State(s), h, Json(v)| run(s, h, Action::Publish(v))),
        )
        .route(
            "/client/v1/agent-shares/requests",
            get(|State(s), h| run(s, h, Action::Requests)),
        )
        .route(
            "/client/v1/agent-shares/{id}/revoke",
            post(|State(s), h, Path(id), Json(v)| run(s, h, Action::Revoke(id, v))),
        )
        .route(
            "/client/v1/agent-shares/{id}/stop",
            post(|State(s), h, Path(id), Json(v)| run(s, h, Action::Stop(id, v))),
        )
        .route(
            "/client/v1/agent-shares/requests/{permission}/answer",
            post(|State(s), h, Path(id), Json(v)| run(s, h, Action::Answer(None, id, v))),
        )
        .route(
            "/client/v1/delegations",
            get(|State(s), h, Query(q): Query<Page>| {
                run(
                    s,
                    h,
                    Action::Delegations(q.group.unwrap_or_else(|| "active".into())),
                )
            }),
        )
        .route(
            "/client/v1/works/{id}/steps",
            get(|State(s), h, Path(id), Query(q): Query<Page>| {
                run(s, h, Action::Steps(id, q.after, q.limit.unwrap_or(50)))
            }),
        )
        .route(
            "/client/v1/works/{id}/native-requests/{permission}/answer",
            post(|State(s), h, Path((id, permission)), Json(v)| {
                run(s, h, Action::Answer(Some(id), permission, v))
            }),
        )
        .route(
            "/client/v1/acp/sessions/{id}/requests/{request}/cancel",
            post(|State(s), h, Path((id, request))| run(s, h, Action::Cancel(id, request))),
        )
}

async fn instances(db: &mut SqliteConnection, who: &Principal) -> Result<Vec<Value>> {
    let rows = sqlx::query("SELECT i.id,i.device,i.catalog,d.label FROM agent_instances i
        JOIN personal_devices d ON d.id=i.device AND d.purpose='connector' AND d.revoked IS NULL
        JOIN device_origins o ON o.device_id=d.id JOIN persons p ON p.id=o.original_person AND p.enabled
        WHERE NOT i.removed AND coalesce(p.current_root,p.id)=? ORDER BY d.label,i.id")
        .bind(&who.root).fetch_all(db).await?;
    rows.into_iter().map(|row| {
        let spec: Value = serde_json::from_str(row.get("catalog"))?;
        Ok(json!({"instance_id":row.get::<&str,_>("id"),"label":spec["label"],"driver":spec["driver"],
            "device":{"id":row.get::<&str,_>("device"),"label":row.get::<&str,_>("label")}}))
    }).collect()
}

async fn grant(db: &mut SqliteConnection, row: &SqliteRow, provider: bool) -> Result<Value> {
    let id: &str = row.get("id");
    let revoked: Option<i64> = row.get("revoked");
    let mut data = json!({"id":id,"label":row.get::<&str,_>("label"),"state":row.get::<&str,_>("state"),
        "driver":row.get::<Option<&str>,_>("driver"),"created_at":credentials::stamp(row.get("created"))?,
        "revoked_at":revoked.map(credentials::stamp).transpose()?});
    if provider {
        let mut operations = Vec::new();
        let rows = sqlx::query("SELECT c.key,c.intent,c.created,c.state,d.state AS current_state
            FROM agent_share_runs g JOIN work_native_controls c ON c.work=g.work
            JOIN work_delegations d ON d.work=g.work WHERE g.grant_id=? AND c.intent='prompt'
            AND NOT EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event WHERE s.work=g.work)
            ORDER BY c.created DESC,c.key LIMIT 100")
            .bind(id).fetch_all(&mut *db).await?;
        for op in rows {
            let state: &str = op.get("state");
            operations.push(json!({"operation_id":op.get::<&str,_>("key"),"action":op.get::<&str,_>("intent"),
                "created_at":credentials::stamp(op.get::<i64,_>("created")/1000)?,
                "pending":matches!(state,"pending"|"writing"|"unknown"),"status":state,
                "executed":match state {"settled"|"sent"=>Some(true),"refused"=>Some(false),_=>None},
                "detached":op.get::<&str,_>("current_state")=="released"}));
        }
        data["operations"] = json!(operations);
        data["instance_id"] = json!(row.get::<&str, _>("instance"));
        data["grantee"] = json!({"person_id":row.get::<&str,_>("grantee"),"name":row.get::<&str,_>("grantee_name")});
    } else {
        data["provider"] = json!(row.get::<&str, _>("provider_name"));
    }
    Ok(data)
}

pub(super) async fn overview(db: &mut SqliteConnection, who: &Principal) -> Result<Value> {
    let mut published = Vec::new();
    let mut received = Vec::new();
    let rows = sqlx::query(
        "SELECT * FROM agent_share_status WHERE provider=?1 OR grantee=?1 ORDER BY created DESC,id",
    )
    .bind(&who.root)
    .fetch_all(&mut *db)
    .await?;
    for row in rows {
        if row.get::<&str, _>("provider") == who.root {
            published.push(grant(db, &row, true).await?);
        } else {
            received.push(grant(db, &row, false).await?);
        }
    }
    let candidates = grants::overview(db, who).await?["candidates"].clone();
    Ok(
        json!({"published":published,"received":received,"instances":instances(db,who).await?,"candidates":candidates}),
    )
}

fn field<'a>(body: &'a Value, key: &str) -> Result<&'a str> {
    Ok(body[key]
        .as_str()
        .filter(|s| !s.trim().is_empty())
        .ok_or("validation_error")?)
}

async fn published(db: &mut SqliteConnection, who: &Principal, id: &str) -> Result<Value> {
    let row = sqlx::query("SELECT * FROM agent_share_status WHERE provider=? AND id=?")
        .bind(&who.root)
        .bind(id)
        .fetch_optional(&mut *db)
        .await?
        .ok_or("not_found")?;
    grant(db, &row, true).await
}

pub(super) async fn publish(
    db: &mut SqliteConnection,
    who: &Principal,
    body: &Value,
) -> Result<Value> {
    let instance = field(body, "instance_id")?;
    let grantee = field(body, "grantee_person_id")?;
    credentials::uuid(grantee)?;
    let label = field(body, "label")?.trim();
    if label.chars().count() > 128 || grantee == who.root {
        return Err("validation_error".into());
    }
    if !instances(db, who)
        .await?
        .iter()
        .any(|i| i["instance_id"] == instance)
    {
        return Err("not_found".into());
    }
    let enabled: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM persons WHERE id=? AND enabled AND current_root IS NULL)",
    )
    .bind(grantee)
    .fetch_one(&mut *db)
    .await?;
    if !enabled {
        return Err("not_found".into());
    }
    let id = new_id(db).await?;
    let written = sqlx::query("INSERT INTO agent_shares(id,instance,provider,grantee,label,created)
        VALUES(?,?,?,?,?,unixepoch()) ON CONFLICT(instance,grantee) WHERE revoked IS NULL DO NOTHING")
        .bind(&id).bind(instance).bind(&who.root).bind(grantee).bind(label).execute(&mut *db).await?;
    if written.rows_affected() == 0 {
        return Err("request_conflict".into());
    }
    published(db, who, &id).await
}

async fn scope(db: &mut SqliteConnection, id: &str) -> Result<(Scope, String)> {
    let (principal,entry,manager) = sqlx::query_as::<_,(String,String,String)>(
        "SELECT principal,entry,owner_execution FROM work_nodes WHERE id=? AND goal IS NOT NULL
         AND NOT EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event WHERE s.work=?)")
        .bind(id).bind(id).fetch_optional(db).await?.ok_or("not_found")?;
    Ok((
        Scope {
            principal,
            entry,
            work: None,
            child: false,
        },
        manager,
    ))
}

// A public ID identifies the original turn-scoped permission, even when a native
// process reuses the same permission string on its next turn.
async fn questions(db: &mut SqliteConnection, who: &Principal) -> Result<Vec<Value>> {
    let rows = sqlx::query("SELECT r.id AS id,r.work,r.turn,r.permission,r.tool,r.kind,r.received,
        g.id AS grant_id,g.label,g.grantee_name FROM client_native_permissions r
        JOIN work_delegations d ON d.work=r.work AND d.turn=r.turn
        JOIN agent_share_runs a ON a.work=d.work JOIN agent_share_status g ON g.id=a.grant_id
        WHERE g.provider=? AND g.state='active' AND r.answer_state='open' AND r.answer_at='deny_only'
        AND NOT EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event WHERE s.work=d.work)
        ORDER BY r.received,r.id").bind(&who.root).fetch_all(db).await?;
    rows.into_iter()
        .map(|r| {
            Ok(json!({"permission_id":r.get::<i64,_>("id").to_string(),
        "grant_id":r.get::<&str,_>("grant_id"),"grant_label":r.get::<&str,_>("label"),
        "grantee":r.get::<&str,_>("grantee_name"),"operation_id":r.get::<&str,_>("turn"),
        "tool":r.get::<Option<&str>,_>("tool"),"request":r.get::<&str,_>("kind"),
        "options":null,"received_at":credentials::stamp(r.get::<i64,_>("received")/1000)?}))
        })
        .collect()
}

async fn delegations(db: &mut SqliteConnection, who: &Principal, group: &str) -> Result<Value> {
    if !matches!(group, "active" | "ended") {
        return Err("validation_error".into());
    }
    let rows = sqlx::query("SELECT d.*,w.parent FROM work_delegations d JOIN work_nodes w ON w.id=d.work
        JOIN persons p ON p.id=w.principal AND p.enabled WHERE coalesce(p.current_root,p.id)=?
        AND (w.status IN ('completed','failed','cancelled'))=?
        AND NOT EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event WHERE s.work=w.id)
        ORDER BY w.updated DESC,w.id LIMIT 200").bind(&who.root).bind(group=="ended").fetch_all(&mut *db).await?;
    let mut items = Vec::new();
    for row in rows {
        let id: &str = row.get("work");
        let mut item = work::project(db, who, id).await?;
        let pending = sqlx::query(
            "SELECT id,kind,answer_at,received,turn FROM client_native_permissions
            WHERE work=? AND turn=? AND answer_state='open' ORDER BY received,id",
        )
        .bind(id)
        .bind(row.get::<Option<&str>, _>("turn"))
        .fetch_all(&mut *db)
        .await?;
        let mut requests = Vec::new();
        for p in pending {
            requests.push(json!({"permission_id":p.get::<i64,_>("id").to_string(),
                "operation_id":p.get::<&str,_>("turn"),"kind":p.get::<&str,_>("kind"),
                "answer_at":p.get::<&str,_>("answer_at"),"received_at":credentials::stamp(p.get::<i64,_>("received")/1000)?}));
        }
        item["parent_work_id"] = json!(row.get::<Option<&str>, _>("parent"));
        item["delegation"] = json!({"id":id,"executor":{"device_id":row.get::<&str,_>("device"),
            "agent":row.get::<&str,_>("agent"),"session":row.get::<Option<&str>,_>("session")},
            "relationship":row.get::<&str,_>("relationship"),"state":row.get::<&str,_>("state"),
            "status_line":row.get::<&str,_>("state"),"pending":requests});
        items.push(item);
    }
    Ok(json!({"delegations":items}))
}

async fn steps(
    db: &mut SqliteConnection,
    who: &Principal,
    id: &str,
    after: Option<&str>,
    limit: i64,
) -> Result<Value> {
    credentials::uuid(id)?;
    let projection = work::project(db, who, id).await?;
    if limit < 1 {
        return Err("validation_error".into());
    }
    let limit = limit.min(100);
    let cursor = match after {
        Some(raw) => {
            let (owner, n) = raw.split_once(':').ok_or("validation_error")?;
            if owner != id {
                return Err("validation_error".into());
            }
            n.parse::<i64>()?
        }
        None => 0,
    };
    if cursor < 0 {
        return Err("validation_error".into());
    }
    // Trace entries are ephemeral; the ordered list is anchored in durable tool
    // charges. No argument, result body, credential or native session is exposed.
    let rows = sqlx::query("SELECT c.rowid AS seq,o.target,o.state,c.admitted_at,
        (SELECT max(t.created) FROM control_trace_entries t WHERE t.execution=c.execution AND t.operation=c.operation AND t.kind='tool') AS touched
        FROM tool_charges c JOIN work_runs r ON r.execution=c.execution
        JOIN operations o ON o.namespace=c.execution AND o.operation_id=c.operation
        WHERE r.work=? AND c.rowid>? ORDER BY c.rowid LIMIT ?")
        .bind(id).bind(cursor).bind(limit+1).fetch_all(&mut *db).await?;
    let mut items = Vec::new();
    for r in rows.iter().take(limit as usize) {
        let tool: &str = r.get("target");
        let kind = match tool {
            "send" => "message",
            "read_chat" => "chat",
            "webpage_read" => "web",
            "web_search" => "search",
            "computer" => "computer",
            "terminal" => "terminal",
            "browser" => "browser",
            "agent_control" => "agent_control",
            "manage_task" | "start_subtask" | "message_task" => "task",
            "wait" => "wait",
            _ => "tool",
        };
        let stamp: Option<i64> = r.get("admitted_at");
        let updated: Option<i64> = r.get("touched");
        let start = stamp
            .map(|n| if n > 10_000_000_000 { n / 1000 } else { n })
            .or(updated)
            .unwrap_or(0);
        let end = updated.unwrap_or(start).max(start);
        items.push(json!({"step_id":format!("{id}:{}",r.get::<i64,_>("seq")),
            "category":kind,"label":tool,"record":tool,"status":r.get::<&str,_>("state"),
            "created_at":credentials::stamp(start)?,"updated_at":credentials::stamp(end)?,
            "artifacts":[],"kind":kind,"tool":tool,"action":null,"detail":{"record_seconds":end-start}}));
    }
    let next = (rows.len() > limit as usize).then(|| items[items.len() - 1]["step_id"].clone());
    let children = sqlx::query("SELECT w.id,w.goal,w.status,r.revision FROM work_nodes w
        JOIN personal_work_revisions r ON r.work=w.id JOIN persons p ON p.id=w.principal AND p.enabled
        WHERE w.parent=? AND w.goal IS NOT NULL AND coalesce(p.current_root,p.id)=?
          AND NOT EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event WHERE s.work=w.id)
        ORDER BY w.updated DESC,w.id").bind(id).bind(&who.root).fetch_all(&mut *db).await?;
    let mut visible = Vec::new();
    for child in children {
        let work_id: &str = child.get("id");
        personal::owner(db, &who.root, work_id).await?;
        visible.push(json!({"work_id":work_id,"goal":child.get::<&str,_>("goal"),
            "state":child.get::<&str,_>("status"),"revision":child.get::<i64,_>("revision")}));
    }
    let (count,last):(i64,i64) = sqlx::query_as("SELECT
        (SELECT count(*) FROM tool_charges c JOIN work_runs r ON r.execution=c.execution WHERE r.work=?1),
        (SELECT coalesce(max(t.id),0) FROM control_trace_entries t JOIN work_runs r ON r.execution=t.execution
            WHERE r.work=?1 AND t.kind='tool')").bind(id).fetch_one(&mut *db).await?;
    Ok(
        json!({"steps":items,"next_after":next,"children":visible,"wait":current_wait(db,id).await?,
        "steps_token":format!("{count}:{last}"),"work_revision":projection["revision"]}),
    )
}

/// A pending batch has one original execution and one main_inputs row per
/// prompt. Every input already has a dependency, even before Main reads it.
async fn withdraw_input(
    db: &mut SqliteConnection,
    actor: &Principal,
    event: i64,
    session: &str,
) -> Result<bool> {
    let batch = sqlx::query(
        "SELECT x.id,x.source,x.state,x.work_id,i.consumed,
        EXISTS(SELECT 1 FROM main_inputs b WHERE b.execution=x.id AND b.event<>i.event) AS merged
        FROM main_inputs i JOIN executions x ON x.id=i.execution
        JOIN main_turns t ON t.execution=x.id AND t.conversation=?
        WHERE i.event=? AND x.original_actor=?",
    )
    .bind(session)
    .bind(event)
    .bind(&actor.request_person)
    .fetch_optional(&mut *db)
    .await?;
    if let Some(row) = batch.filter(|row| row.get::<bool, _>("merged")) {
        if row.get::<bool, _>("consumed") {
            return Ok(false);
        }
        let execution: &str = row.get("id");
        if row.get::<i64, _>("source") == event {
            // The first request anchors the original execution. Return the
            // untouched siblings to admission, preserving every source ID.
            // Never move a paid request, an active Work or a consumed input.
            if row.get::<&str, _>("state") != "pending"
                || row.get::<Option<&str>, _>("work_id").is_some()
                || sqlx::query_scalar::<_, bool>(
                    "SELECT EXISTS(SELECT 1 FROM activations WHERE execution=?1)
                    OR EXISTS(SELECT 1 FROM main_inputs WHERE execution=?1 AND consumed)",
                )
                .bind(execution)
                .fetch_one(&mut *db)
                .await?
            {
                return Ok(false);
            }
            sqlx::query(
                "DELETE FROM main_dependencies WHERE execution=?1 AND event IN
                (SELECT event FROM main_inputs WHERE execution=?1 AND event<>?2)",
            )
            .bind(execution)
            .bind(event)
            .execute(&mut *db)
            .await?;
            sqlx::query("DELETE FROM main_inputs WHERE execution=? AND event<>?")
                .bind(execution)
                .bind(event)
                .execute(&mut *db)
                .await?;
        } else {
            // A secondary input has no claim of its own yet. Detach only
            // that row before claiming it below; leaving consumed=1 would
            // still allow manage_task to select it as an independent goal.
            sqlx::query("DELETE FROM main_inputs WHERE execution=? AND event=? AND consumed=0")
                .bind(execution)
                .bind(event)
                .execute(&mut *db)
                .await?;
            sqlx::query("DELETE FROM main_dependencies WHERE execution=? AND event=?")
                .bind(execution)
                .bind(event)
                .execute(&mut *db)
                .await?;
        }
    }
    let unclaimed: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM accepted_sources WHERE event_id=?1)
        AND NOT EXISTS(SELECT 1 FROM executions WHERE source=?1)
        AND NOT EXISTS(SELECT 1 FROM main_inputs WHERE event=?1)
        AND NOT EXISTS(SELECT 1 FROM work_wait_routed WHERE event=?1)
        AND NOT EXISTS(SELECT 1 FROM work_explicit_answers WHERE event=?1)",
    )
    .bind(event)
    .fetch_one(&mut *db)
    .await?;
    if unclaimed {
        crate::ingress::admit::claim(db, event).await?;
    }
    let changed = sqlx::query(
        "UPDATE executions SET cancelled=1,state='held' WHERE source=? AND original_actor=?
        AND state IN ('pending','running') AND NOT cancelled AND work_id IS NULL",
    )
    .bind(event)
    .bind(&actor.request_person)
    .execute(&mut *db)
    .await?
    .rows_affected();
    Ok(changed > 0)
}

async fn cancel_prompt(
    db: &mut SqliteConnection,
    who: &Principal,
    session: &str,
    request: &str,
) -> Result<Value> {
    credentials::uuid(request)?;
    client21::load_session(db, who, session).await?;
    let actor =
        super::selection::delegated(db, &who.device, Purpose::Chat, Some(session), true).await?;
    let mut receipt = work::receipt(db, &actor, request).await?;
    if receipt["operation_kind"] != "message" || receipt["conversation_id"] != session {
        return Err("not_found".into());
    }
    let event = receipt["event_id"].as_i64().ok_or("not_found")?;
    if let Some(saved) = sqlx::query_scalar::<_, String>(
        "SELECT result FROM personal_prompt_cancellations WHERE event=?",
    )
    .bind(event)
    .fetch_optional(&mut *db)
    .await?
    {
        return Ok(serde_json::from_str(&saved)?);
    }
    // Only roots commissioned by this exact event are cancellation targets.
    // An input that merely arrived while another Work was running is not a root.
    let roots: Vec<(String,i64,String)> = sqlx::query_as(
        "SELECT w.id,r.revision,w.status FROM work_accept_sources a
         JOIN work_nodes w ON w.id=a.work AND w.parent IS NULL JOIN personal_work_revisions r ON r.work=w.id
         JOIN persons p ON p.id=w.principal AND p.enabled
         WHERE a.event=? AND w.entry=? AND coalesce(p.current_root,p.id)=? ORDER BY w.rowid")
        .bind(event).bind(session).bind(&actor.root).fetch_all(&mut *db).await?;
    let mut cancelled = Vec::new();
    for (id, revision, state) in roots {
        let tree: Vec<String> = sqlx::query_scalar("WITH RECURSIVE branch(id,depth) AS (
            SELECT ?,0 UNION ALL SELECT w.id,b.depth+1 FROM work_nodes w JOIN branch b ON w.parent=b.id)
            SELECT w.id FROM branch b JOIN work_nodes w ON w.id=b.id
            WHERE w.status NOT IN ('completed','failed') ORDER BY b.depth,w.rowid")
            .bind(&id).fetch_all(&mut *db).await?;
        if !matches!(state.as_str(), "completed" | "cancelled" | "failed") {
            let manager = personal::owner(db, &actor.root, &id).await?;
            personal::cancel(
                db,
                &id,
                &manager,
                &format!("client-acp:{request}:{id}"),
                revision,
            )
            .await?;
        }
        cancelled.extend(tree);
    }
    let withdrawn = withdraw_input(db, &actor, event, session).await?;
    receipt["cancelled"] = json!(withdrawn || !cancelled.is_empty());
    receipt["cancelled_work_ids"] = json!(cancelled);
    sqlx::query("INSERT INTO personal_prompt_cancellations VALUES(?,?)")
        .bind(event)
        .bind(receipt.to_string())
        .execute(db)
        .await?;
    Ok(receipt)
}

async fn answer(
    db: &mut SqliteConnection,
    who: &Principal,
    id: Option<&str>,
    permission: &str,
    body: &Value,
    key: &str,
) -> Result<Value> {
    let number = permission.parse::<i64>().map_err(|_| "not_found")?;
    let answer = match (&body["option_id"], &body["response"]) {
        (Value::String(option), Value::Null)
            if !option.trim().is_empty() && option.len() <= 512 =>
        {
            json!(option)
        }
        (Value::Null, v @ Value::Object(_)) if v.to_string().len() <= 65536 => v.clone(),
        _ => return Err("validation_error".into()),
    };
    let Some(id) = id else {
        return delegation::provider_answer(db, &who.root, number, key, &answer).await;
    };
    credentials::uuid(id)?;
    personal::owner(db, &who.root, id).await?;
    let row = sqlx::query(
        "SELECT r.permission,r.answer_at,r.answer_state,d.relationship
        FROM client_native_permissions r JOIN work_delegations d ON d.work=r.work AND d.turn=r.turn
        WHERE r.work=? AND r.id=?",
    )
    .bind(id)
    .bind(number)
    .fetch_optional(&mut *db)
    .await?
    .ok_or("not_found")?;
    if row.get::<&str, _>("relationship") == "observe" {
        return Err("observe_only".into());
    }
    if row.get::<&str, _>("answer_state") != "open" {
        return Err("precondition_failed".into());
    }
    match row.get::<&str, _>("answer_at") {
        "yuki_or_user" => (),
        "deny_only" if answer == "deny" => (),
        _ => return Err("forbidden".into()),
    }
    let (s, manager) = scope(db, id).await?;
    let result = delegation::message(
        db,
        &s,
        &manager,
        key,
        id,
        "",
        Some(row.get("permission")),
        Some(&answer),
        None,
    )
    .await?;
    Ok(
        json!({"work_id":id,"permission_id":permission,"operation_id":result["control"],"status":"queued","replay":false}),
    )
}

pub(super) async fn stop(
    db: &mut SqliteConnection,
    who: &Principal,
    id: &str,
    operation: Option<&str>,
    key: &str,
) -> Result<Vec<Value>> {
    let runs: Vec<(String, String, String)> = sqlx::query_as(
        "SELECT a.work,d.turn,w.owner_execution
        FROM agent_share_runs a JOIN work_delegations d ON d.work=a.work
        JOIN work_nodes w ON w.id=a.work JOIN agent_share_status g ON g.id=a.grant_id
        WHERE g.id=?1 AND g.provider=?2 AND d.turn IS NOT NULL AND (?3 IS NULL OR d.turn=?3)
          AND d.state NOT IN ('completed','released','failed','cancelled') ORDER BY a.work",
    )
    .bind(id)
    .bind(&who.root)
    .bind(operation)
    .fetch_all(&mut *db)
    .await?;
    if operation.is_some() && runs.is_empty() {
        return Err("not_found".into());
    }
    let mut stopped = Vec::new();
    for (work, turn, exec) in runs {
        let result = delegation::close(
            db,
            None,
            &exec,
            &format!("{key}:{work}"),
            &work,
            "cancelled",
            "provider stop",
        )
        .await?;
        stopped.push(json!({"operation_id":turn,"cancel_operation_id":result["control"],
            "status":if result["control"].is_string() {"queued"} else {"already_requested"},"error":null}));
    }
    Ok(stopped)
}

pub(super) async fn revoke(
    db: &mut SqliteConnection,
    who: &Principal,
    id: &str,
    key: &str,
    stop_requested: bool,
) -> Result<Value> {
    published(db, who, id).await?;
    let mut denied = Vec::new();
    for request in questions(db, who).await? {
        if request["grant_id"] == id {
            let number = field(&request, "permission_id")?.parse::<i64>()?;
            denied.push(
                delegation::provider_answer(
                    db,
                    &who.root,
                    number,
                    &format!("{key}:deny:{number}"),
                    &json!("deny"),
                )
                .await?,
            );
        }
    }
    let told = delegation::notify_share_ended(db, id).await?;
    let stopped = if stop_requested {
        stop(db, who, id, None, key).await?
    } else {
        Vec::new()
    };
    sqlx::query(
        "UPDATE agent_shares SET revoked=coalesce(revoked,unixepoch()) WHERE id=? AND provider=?",
    )
    .bind(id)
    .bind(&who.root)
    .execute(&mut *db)
    .await?;
    let mut result = published(db, who, id).await?;
    result["told_records"] = json!(told);
    result["denied"] = json!(denied);
    result["stopped"] = json!(stopped);
    Ok(result)
}

pub(super) async fn apply(
    db: &mut SqliteConnection,
    who: &Principal,
    action: &Action,
) -> Result<Value> {
    let (body, kind, fields, target): (&Value, &str, &[&str], String) = match action {
        Action::Overview => return overview(db, who).await,
        Action::Requests => return Ok(json!({"requests":questions(db,who).await?})),
        Action::Delegations(group) => return delegations(db, who, group).await,
        Action::Steps(id, cursor, limit) => {
            return steps(db, who, id, cursor.as_deref(), *limit).await;
        }
        Action::Cancel(session, request) => return cancel_prompt(db, who, session, request).await,
        Action::Publish(body) => (
            body,
            "client.agent_share_publish",
            &["instance_id", "grantee_person_id", "label"],
            field(body, "instance_id")?.into(),
        ),
        Action::Revoke(id, body) => (body, "client.agent_share_revoke", &["stop"], id.clone()),
        Action::Stop(id, body) => (
            body,
            "client.agent_share_stop",
            &["operation_id"],
            id.clone(),
        ),
        Action::Answer(id, p, body) => (
            body,
            if id.is_some() {
                "client.native_answer"
            } else {
                "client.agent_share_answer"
            },
            &["option_id", "response"],
            format!("{}:{p}", id.as_deref().unwrap_or("grant")),
        ),
    };
    let request = field(body, "request_id")?;
    credentials::uuid(request)?;
    if body
        .as_object()
        .ok_or("validation_error")?
        .keys()
        .any(|k| k != "request_id" && !fields.contains(&k.as_str()))
    {
        return Err("validation_error".into());
    }
    let digest = credentials::fingerprint(kind, &target, body);
    if let Some(row) = receipts::before_mutation(db, who, request).await? {
        if row.get::<&str, _>("digest") != digest {
            return Err("request_conflict".into());
        }
        authorize_receipt(db, who, &row).await?;
        let mut stored: Value = serde_json::from_str(row.get("result"))?;
        if stored.as_object().is_none_or(|m| m.is_empty()) {
            return Err("source_erased".into());
        }
        if stored.get("replay").is_some() {
            stored["replay"] = json!(true);
        }
        return Ok(stored);
    }
    let event = work::action_event(db, who, request, kind).await?;
    let key = format!("client:{event}");
    let result = match action {
        Action::Publish(_) => publish(db, who, body).await?,
        Action::Stop(id, _) => {
            credentials::uuid(id)?;
            published(db, who, id).await?;
            let operation = if body["operation_id"].is_null() {
                None
            } else {
                Some(field(body, "operation_id")?)
            };
            json!({"grant_id":id,"stopped":stop(db,who,id,operation,&key).await?})
        }
        Action::Revoke(id, _) => {
            credentials::uuid(id)?;
            let stop = body
                .get("stop")
                .map(|v| v.as_bool().ok_or("validation_error"))
                .transpose()?
                .unwrap_or(false);
            revoke(db, who, id, &key, stop).await?
        }
        Action::Answer(id, p, _) => answer(db, who, id.as_deref(), p, body, &key).await?,
        _ => unreachable!(),
    };
    sqlx::query("INSERT INTO personal_receipts VALUES(?,?,?,?,?,?,?,?)")
        .bind(&who.request_person)
        .bind(who.request_scope())
        .bind(request)
        .bind(kind)
        .bind(&target)
        .bind(digest)
        .bind(result.to_string())
        .bind(event)
        .execute(db)
        .await?;
    Ok(result)
}

pub(super) async fn authorize_receipt(
    db: &mut SqliteConnection,
    who: &Principal,
    row: &SqliteRow,
) -> Result<()> {
    let target: &str = row.get("target");
    let result: Value = serde_json::from_str(row.get("result"))?;
    match row.get::<&str, _>("class") {
        "client.native_answer" => {
            let (id, _) = target.split_once(':').ok_or("not_found")?;
            personal::owner(db, &who.root, id).await?;
        }
        "client.agent_share_answer" => {
            let key = field(&result, "operation_id")?;
            sqlx::query_scalar::<_, String>(
                "SELECT g.id FROM agent_shares g JOIN agent_share_runs a ON a.grant_id=g.id
                JOIN work_native_controls c ON c.work=a.work WHERE c.key=? AND g.provider=?",
            )
            .bind(key)
            .bind(&who.root)
            .fetch_optional(db)
            .await?
            .ok_or("not_found")?;
        }
        "client.agent_share_publish" | "client.agent_share_revoke" | "client.agent_share_stop" => {
            let id = result["id"]
                .as_str()
                .or_else(|| result["grant_id"].as_str())
                .ok_or("not_found")?;
            sqlx::query_scalar::<_, String>(
                "SELECT id FROM agent_shares WHERE id=? AND provider=?",
            )
            .bind(id)
            .bind(&who.root)
            .fetch_optional(db)
            .await?
            .ok_or("not_found")?;
        }
        _ => return Err("not_found".into()),
    }
    Ok(())
}

async fn current_wait(db: &mut SqliteConnection, id: &str) -> Result<Value> {
    let row = sqlx::query(
        "SELECT id,mode,deadline,created FROM work_waits WHERE work=? AND state='armed'",
    )
    .bind(id)
    .fetch_optional(&mut *db)
    .await?;
    let Some(wait) = row else {
        return Ok(Value::Null);
    };
    let mut conditions = Vec::new();
    for term in sqlx::query(
        "SELECT kind,target,detail,due FROM work_wait_terms WHERE wait=? ORDER BY ordinal",
    )
    .bind(wait.get::<&str, _>("id"))
    .fetch_all(db)
    .await?
    {
        let kind: &str = term.get("kind");
        conditions.push(match kind {
            "time_due" => {
                json!({"kind":kind,"due_at":credentials::stamp(term.get::<i64,_>("due")/1000)?})
            }
            "owned_run" => json!({"kind":kind,"run_kind":"other"}),
            "plugin_event" => json!({"kind":kind,"plugin_id":term.get::<&str,_>("target"),
                                      "event_type":term.get::<&str,_>("detail")}),
            "conversation" | "question" => json!({"kind":kind}),
            _ => return Err("precondition_failed".into()),
        });
    }
    let deadline = wait
        .get::<Option<i64>, _>("deadline")
        .map(|v| credentials::stamp(v / 1000))
        .transpose()?;
    Ok(
        json!({"mode":wait.get::<&str,_>("mode"),"since":credentials::stamp(wait.get::<i64,_>("created")/1000)?,
        "deadline_at":deadline,"conditions":conditions}),
    )
}
