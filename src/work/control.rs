use super::{
    Request, mailbox,
    progress::{self, View},
    tree::{self, Scope},
};
use crate::{Result, runtime::main::Config};
use serde_json::{Value, json};
use sqlx::SqliteConnection;

fn nonblank<'a>(value: &'a str, key: &str) -> Result<&'a str> {
    Some(value)
        .filter(|v| !v.trim().is_empty())
        .ok_or_else(|| format!("missing {key}").into())
}
struct Page<'a> {
    parent: Option<&'a str>,
    status: Option<&'a str>,
    limit: Option<i64>,
    cursor: Option<&'a str>,
}
async fn list(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    a: Page<'_>,
    children_only: bool,
) -> Result<Value> {
    let parent = a.parent;
    if let Some(parent) = parent {
        tree::authorize(conn, s, parent).await?;
    }
    let status = a
        .status
        .unwrap_or(if children_only { "all" } else { "active" });
    let limit = a.limit.unwrap_or(8).clamp(1, 50);
    let rows:Vec<String>=sqlx::query_scalar("WITH RECURSIVE mine(id) AS(SELECT ?1 UNION SELECT w.id FROM work_nodes w JOIN mine m ON w.parent=m.id) SELECT w.id FROM work_nodes w JOIN executions owner ON owner.id=w.owner_execution WHERE w.principal=?2 AND w.entry=?3 AND w.goal IS NOT NULL AND (NOT ?4 OR w.id IN mine) AND (?5 IS NULL OR w.parent=?5) AND (NOT ?6 OR w.parent IS NOT NULL) AND w.id>?7 AND (?8='all' OR (?8='terminal')=(w.status IN('completed','failed','cancelled'))) AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=owner.source OR i.source IN (SELECT event FROM main_dependencies WHERE execution=owner.id)) ORDER BY w.id LIMIT ?9")
        .bind(&s.work).bind(&s.principal).bind(&s.entry).bind(s.child).bind(parent).bind(children_only).bind(a.cursor.unwrap_or("")).bind(status).bind(limit+1).fetch_all(&mut *conn).await?;
    let mut items = Vec::new();
    for id in rows.iter().take(limit as usize) {
        items.push(progress::read(conn, s, exec, id, View::Overview).await?);
    }
    Ok(
        json!({"items":items,"tasks":items,"next_cursor":if rows.len()>limit as usize{rows.get(limit as usize-1)}else{None}}),
    )
}

pub(super) async fn stop(
    conn: &mut SqliteConnection,
    s: &Scope,
    id: &str,
    exec: &str,
    op: &str,
    status: &str,
    reason: &str,
) -> Result<Value> {
    tree::authorize(conn, s, id).await?;
    let nodes:Vec<String>=sqlx::query_scalar("WITH RECURSIVE branch(id,depth) AS(SELECT ?,0 UNION ALL SELECT w.id,b.depth+1 FROM work_nodes w JOIN branch b ON w.parent=b.id) SELECT id FROM branch ORDER BY depth DESC,id").bind(id).fetch_all(&mut *conn).await?;
    for node in &nodes {
        sqlx::query("UPDATE executions SET cancelled=1,state='held' WHERE id IN(SELECT execution FROM work_runs WHERE work=?) AND state IN('pending','running')").bind(node).execute(&mut *conn).await?;
        tree::terminal(
            conn,
            node,
            exec,
            &format!("{op}:{node}"),
            if node == id { status } else { "cancelled" },
            reason,
        )
        .await?;
    }
    Ok(json!({"work_id":id,"status":status,"affected":nodes}))
}
async fn propose(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    op: &str,
    kind: &str,
    text: &str,
) -> Result<Value> {
    let work = s.work.as_deref().ok_or("current Work required")?;
    tree::authorize(conn, s, work).await?;
    sqlx::query("INSERT INTO work_proposals(execution,operation,logical,work,summary,kind) WITH RECURSIVE ancestors(op) AS(SELECT ?5 UNION SELECT o.parent FROM ancestors a JOIN operations o ON o.namespace=?4 AND o.operation_id=a.op WHERE o.parent IS NOT NULL) SELECT ?4,?5,i.logical,?1,?2,?3 FROM model_tool_intents i JOIN ancestors a ON a.op=i.operation_id WHERE i.execution=?4 LIMIT 1 RETURNING operation")
        .bind(work).bind(text).bind(kind).bind(exec).bind(op).fetch_one(&mut *conn).await?;
    Ok(json!({"work_id":work,"proposal":kind,"settlement":"after_original_batch"}))
}
async fn steer(
    conn: &mut SqliteConnection,
    s: &Scope,
    id: &str,
    exec: &str,
    op: &str,
    instruction: &str,
) -> Result<Value> {
    tree::authorize(conn, s, id).await?;
    if instruction.trim().is_empty() {
        return Err("new Work input required".into());
    }
    sqlx::query("DELETE FROM work_suspensions WHERE work=?")
        .bind(id)
        .execute(&mut *conn)
        .await?;
    sqlx::query(
        "UPDATE work_waits SET state='cancelled' WHERE work=? AND state IN('proposed','armed')",
    )
    .bind(id)
    .execute(&mut *conn)
    .await?;
    mailbox::put(conn, id, exec, op, "instruction", instruction, None).await?;
    let active:Option<String>=sqlx::query_scalar("SELECT x.id FROM work_runs r JOIN executions x ON x.id=r.execution WHERE r.work=? AND x.state IN('pending','running') AND NOT x.cancelled ORDER BY x.rowid DESC LIMIT 1").bind(id).fetch_optional(&mut *conn).await?;
    let run = if let Some(run) = active {
        run
    } else {
        tree::wake(conn, id, exec, op).await?
    };
    Ok(json!({"work_id":id,"execution":run,"status":"active"}))
}
struct Assignment<'a> {
    goal: &'a str,
    context: &'a Option<Value>,
    acceptance: &'a Option<Value>,
    files: &'a Option<Value>,
}
async fn derive(
    conn: &mut SqliteConnection,
    cfg: &Config,
    s: &Scope,
    exec: &str,
    op: &str,
    a: Assignment<'_>,
) -> Result<Value> {
    let parent = s.work.as_deref().ok_or("derive requires current Work")?;
    let id = tree::create(
        conn,
        cfg,
        exec,
        s,
        nonblank(a.goal, "goal")?,
        Some(parent),
        false,
    )
    .await?;
    if a.context.is_some() || a.files.is_some() || a.acceptance.is_some() {
        mailbox::put(
            conn,
            &id,
            exec,
            op,
            "assignment",
            &json!({"context":a.context,"files":a.files,"acceptance":a.acceptance}).to_string(),
            None,
        )
        .await?;
    }
    let run = tree::wake(conn, &id, exec, op).await?;
    Ok(json!({"child_id":id,"work_id":id,"parent_work_id":parent,"execution":run}))
}
/// A child's message to its parent: a question it may wait on, or a note.
async fn to_parent(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    op: &str,
    text: &str,
    ask: bool,
) -> Result<Value> {
    let parent: Option<String> = sqlx::query_scalar("SELECT parent FROM work_nodes WHERE id=?")
        .bind(&s.work)
        .fetch_optional(&mut *conn)
        .await?
        .flatten();
    let parent = parent.ok_or("child ID required")?;
    let body = nonblank(text, "text")?;
    if ask {
        let work = s.work.as_deref().ok_or("current child Work required")?;
        let response = super::questions::parent_question(conn, work, exec, op, body)
            .await?
            .ok_or("unknown original parent")?;
        if response["wait"] == true {
            propose(conn, s, exec, op, "need_input", body).await?;
        }
        return Ok(response);
    }
    let key = mailbox::put(conn, &parent, exec, op, "message", body, None).await?;
    Ok(json!({"work_id":parent,"message_id":key.to_string()}))
}
async fn to_child(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    op: &str,
    id: &str,
    text: &str,
    reply_to: Option<&str>,
) -> Result<Value> {
    tree::authorize(conn, s, id).await?;
    let owned: bool = sqlx::query_scalar("SELECT parent IS NOT NULL FROM work_nodes WHERE id=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    if !owned {
        return Err("original target is not a child".into());
    }
    let reply = reply_to.map(str::parse::<i64>).transpose()?;
    let body = nonblank(text, "text")?;
    let key = mailbox::put(
        conn,
        id,
        exec,
        op,
        if reply.is_some() { "reply" } else { "message" },
        body,
        reply,
    )
    .await?;
    if reply.is_some() {
        let status: String = sqlx::query_scalar("SELECT status FROM work_nodes WHERE id=?")
            .bind(id)
            .fetch_one(&mut *conn)
            .await?;
        if status == "need_input" {
            tree::wake(conn, id, exec, op).await?;
        }
    }
    Ok(json!({"work_id":id,"message_id":key.to_string()}))
}
async fn start(
    conn: &mut SqliteConnection,
    cfg: &Config,
    s: &Scope,
    exec: &str,
    op: &str,
    goal: &str,
) -> Result<Value> {
    if s.child {
        return Err("delegated worker already owns its Work".into());
    }
    let queued = s.work.is_some();
    let id = tree::create(conn, cfg, exec, s, nonblank(goal, "goal")?, None, queued).await?;
    let event: Option<i64> =
        sqlx::query_scalar("SELECT max(event) FROM main_inputs WHERE execution=? AND consumed")
            .bind(exec)
            .fetch_one(&mut *conn)
            .await?;
    if queued && event.is_none() {
        return Err("independent Work requires new original human input".into());
    }
    if let Some(event) = event {
        sqlx::query("INSERT INTO work_accept_sources VALUES(?,?)")
            .bind(event)
            .bind(&id)
            .execute(&mut *conn)
            .await
            .map_err(|_| "original input already accepted; update or resume its Work")?;
    }
    if queued {
        tree::wake(conn, &id, exec, op).await?;
    } else {
        tree::attach(conn, &id, exec, op, "accept").await?;
    }
    Ok(json!({"work_id":id,"attached":!queued,"queued":queued}))
}
async fn update(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    target: Option<&str>,
    goal: Option<&str>,
    note: Option<&Value>,
) -> Result<Value> {
    let id = s.work.as_deref().ok_or("update requires current Work")?;
    if target.is_some_and(|target| target != id) {
        return Err("update only changes current Work".into());
    }
    tree::authorize(conn, s, id).await?;
    let goal = goal.filter(|g| !g.trim().is_empty());
    if note.is_none() && goal.is_none() {
        return Err("goal or context_note required".into());
    }
    if let Some(note) = note {
        super::note::validate(conn, id, exec, note).await?;
    }
    tree::provenance(conn, id, exec).await?;
    sqlx::query("UPDATE work_nodes SET goal=coalesce(?,goal),note=coalesce(?,note) WHERE id=?")
        .bind(goal)
        .bind(note.map(Value::to_string))
        .bind(id)
        .execute(&mut *conn)
        .await?;
    tree::detail(conn, s, id).await
}
/// manage_task(resume) reopens a task only from a neutral foreground (A1 work_control).
async fn resume(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    op: &str,
    id: Option<&str>,
    text: Option<&str>,
) -> Result<Value> {
    if s.work.is_some() {
        return Err("resume_requires_neutral_foreground".into());
    }
    let id = id.ok_or("resume_work_not_authorized")?;
    let status: Option<String> = sqlx::query_scalar("SELECT status FROM work_nodes WHERE id=?")
        .bind(id)
        .fetch_optional(&mut *conn)
        .await?;
    if status.is_none_or(|s| matches!(s.as_str(), "completed" | "cancelled")) {
        return Err("resume_work_not_authorized".into());
    }
    steer(
        conn,
        s,
        id,
        exec,
        op,
        text.unwrap_or("Resume the original Work"),
    )
    .await
}
pub async fn run(
    conn: &mut SqliteConnection,
    cfg: &Config,
    s: &Scope,
    exec: &str,
    op: &str,
    request: &Request,
) -> Result<Value> {
    let current = s.work.as_deref();
    match request {
        Request::Get {
            id,
            messages,
            limit,
            cursor,
        } => {
            let view = if *messages {
                View::Messages(*limit, cursor.as_deref())
            } else {
                View::Summary(*limit)
            };
            progress::read(conn, s, exec, id, view).await
        }
        Request::List {
            parent,
            status,
            limit,
            cursor,
        } => {
            let page = Page {
                parent: parent.as_deref(),
                status: status.as_deref(),
                limit: *limit,
                cursor: cursor.as_deref(),
            };
            list(conn, s, exec, page, false).await
        }
        Request::Start { goal } => start(conn, cfg, s, exec, op, goal).await,
        Request::Update { id, goal, note } => {
            update(conn, s, exec, id.as_deref(), goal.as_deref(), note.as_ref()).await
        }
        Request::Finish { result } => propose(conn, s, exec, op, "completed", result).await,
        Request::Stop { id, reason, cancel } => {
            let id = id.as_deref().or(current).ok_or("original Work required")?;
            let status = if *cancel { "cancelled" } else { "failed" };
            stop(conn, s, id, exec, op, status, reason).await
        }
        Request::Resume { id, text } => {
            resume(conn, s, exec, op, id.as_deref(), text.as_deref()).await
        }
        Request::Wait(proposal) => {
            // A root task waiting only for the next message is waiting for its user, as in A1:
            // its client can answer it, and a reply in its conversation resumes it.
            if matches!(proposal.terms.as_slice(), [super::wait::Term::Message])
                && let Some(work) = s.work.as_deref()
                && sqlx::query_scalar::<_, bool>("SELECT parent IS NULL FROM work_nodes WHERE id=?")
                    .bind(work)
                    .fetch_optional(&mut *conn)
                    .await?
                    == Some(true)
            {
                return propose(conn, s, exec, op, "need_input", "").await;
            }
            super::wait::propose(conn, s, exec, op, proposal).await
        }
        Request::Subtask {
            goal,
            context,
            acceptance,
            files,
        } => {
            let assignment = Assignment {
                goal,
                context,
                acceptance,
                files,
            };
            derive(conn, cfg, s, exec, op, assignment).await
        }
        Request::Message {
            child: None,
            text,
            ask,
            ..
        } => {
            let mut sent = to_parent(conn, s, exec, op, text, *ask).await?;
            let stamp = chrono::DateTime::from_timestamp_millis(tree::tick()?)
                .ok_or("invalid worker report time")?;
            if sent["wait"] == true {
                sent["status"] = json!("waiting_parent");
            }
            sent["at"] = json!(stamp.to_rfc3339());
            Ok(sent)
        }
        Request::Message {
            child: Some(id),
            text,
            reply_to,
            ..
        } => to_child(conn, s, exec, op, id, text, reply_to.as_deref()).await,
    }
}
