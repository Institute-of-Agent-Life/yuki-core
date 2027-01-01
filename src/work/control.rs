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
        tree::within(conn, s, parent).await?;
    }
    let status = a
        .status
        .unwrap_or(if children_only { "all" } else { "active" });
    let limit = a.limit.unwrap_or(8).clamp(1, 50);
    let stopped = crate::runtime::main::watchdog::stopped_work("w.id");
    let rows:Vec<String>=sqlx::query_scalar(&format!("SELECT w.id FROM work_nodes w JOIN executions owner ON owner.id=w.owner_execution WHERE w.principal=?1 AND w.entry=?2 AND w.goal IS NOT NULL AND (?3 IS NOT NULL OR ?4 OR w.goal<>'' OR w.status NOT IN('completed','cancelled')) AND (?3 IS NULL OR w.parent=?3) AND (NOT ?4 OR w.parent IS NOT NULL) AND w.id>?5 AND (?6='all' OR (?6='terminal')=(w.status IN('completed','failed','cancelled') OR {stopped})) AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=owner.source OR i.source IN (SELECT event FROM main_dependencies WHERE execution=owner.id)) ORDER BY w.id LIMIT ?7"))
        .bind(&s.principal).bind(&s.entry).bind(parent).bind(children_only).bind(a.cursor.unwrap_or("")).bind(status).bind(limit+1).fetch_all(&mut *conn).await?;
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
    let record = super::delegation::is_record(conn, id).await?;
    if let Err(denied) = tree::authorize(conn, s, id).await {
        return Err(if record {
            super::delegation::foreign(denied)
        } else {
            denied
        });
    }
    if !record && s.work.as_deref() != Some(id) {
        // What an earlier session of this conversation left is no longer this turn's own.
        let earlier: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM work_admin_metadata m JOIN main_turns t ON t.execution=?2
              WHERE m.work=?1 AND m.generation<>t.window)",
        )
        .bind(id)
        .bind(exec)
        .fetch_one(&mut *conn)
        .await?;
        if earlier {
            return Err(tree::denied());
        }
        // An ended Work is ended. Only a failed one can still be given up.
        let over: bool = sqlx::query_scalar(
            "SELECT status IN('completed','cancelled') OR (status='failed' AND ?2!='cancelled') FROM work_nodes WHERE id=?1",
        )
        .bind(id)
        .bind(status)
        .fetch_one(&mut *conn)
        .await?;
        if over {
            return Err("precondition_failed".into());
        }
    }
    halt(conn, s.work.as_deref(), exec, op, id, status, reason, false).await
}
/// The one cancel of a Work and everything under it, for the model, the Client and the Operator.
/// Deepest first: a delegation record, the target included, gets its device's cancel (an
/// observation, its detach) under the authority its run was started with; any other Work's live
/// runs stop. `every_run` also marks the runs that already ended, as the Operator's cancel does.
#[allow(clippy::too_many_arguments)]
pub(super) async fn halt(
    conn: &mut SqliteConnection,
    issuer: Option<&str>,
    exec: &str,
    op: &str,
    id: &str,
    status: &str,
    reason: &str,
    every_run: bool,
) -> Result<Value> {
    let stopped = crate::runtime::main::watchdog::stopped_work("w.id");
    let branch:Vec<(String,bool,bool)>=sqlx::query_as(&format!("WITH RECURSIVE branch(id,depth) AS(SELECT ?,0 UNION ALL SELECT w.id,b.depth+1 FROM work_nodes w JOIN branch b ON w.parent=b.id) SELECT b.id,w.status='failed',w.status IN('active','queued') AND {stopped} FROM branch b JOIN work_nodes w ON w.id=b.id ORDER BY b.depth DESC,b.id")).bind(id).fetch_all(&mut *conn).await?;
    let mut out = json!({"work_id":id,"status":status});
    for (node, failed, stopped) in &branch {
        // A failed Work is given up only by name; under another one it stays failed, and what an error stopped
        // stays where it stands.
        if *stopped && node != id {
            continue;
        }
        let closing = match (node == id, *failed) {
            (true, _) => status,
            (false, true) => "failed",
            (false, false) => "cancelled",
        };
        if super::delegation::is_record(conn, node).await? {
            let key = if node == id {
                format!("{exec}:{op}")
            } else {
                format!("{exec}:{op}:{node}")
            };
            let closed =
                super::delegation::close(conn, issuer, exec, &key, node, closing, reason).await?;
            if node == id {
                out = closed;
            }
            continue;
        }
        sqlx::query(if every_run {
            "UPDATE executions SET cancelled=1,state=CASE WHEN state IN('pending','running') THEN 'held' ELSE state END WHERE id IN(SELECT execution FROM work_runs WHERE work=?)"
        } else {
            "UPDATE executions SET cancelled=1,state='held' WHERE id IN(SELECT execution FROM work_runs WHERE work=?) AND state IN('pending','running')"
        })
        .bind(node)
        .execute(&mut *conn)
        .await?;
        tree::terminal(conn, node, exec, &format!("{op}:{node}"), closing, reason).await?;
    }
    let nodes: Vec<&String> = branch
        .iter()
        .filter(|(node, _, stopped)| !stopped || node == id)
        .map(|(node, ..)| node)
        .collect();
    // An end the Work decided itself is a result its parent reads; one decided for it is not. What the
    // stopped turns held above them may commit.
    let own = super::bound(conn, exec).await?.as_deref() == Some(id);
    if !own || !super::delegation::returned(conn, id, &format!("{exec}:{op}")).await? {
        super::delegation::release_above(conn, id).await?;
    }
    out["affected"] = json!(nodes);
    Ok(out)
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
    mailbox::put(conn, id, exec, op, "instruction", instruction, None).await?;
    let run = take_up(conn, id, exec, op).await?;
    Ok(json!({"work_id":id,"execution":run,"status":"active"}))
}
/// The Work goes on now, in the run it has or in a new one: its pause and its wait are over.
async fn take_up(conn: &mut SqliteConnection, id: &str, exec: &str, op: &str) -> Result<String> {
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
    let active:Option<String>=sqlx::query_scalar("SELECT x.id FROM work_runs r JOIN executions x ON x.id=r.execution WHERE r.work=? AND x.state IN('pending','running') AND NOT x.cancelled ORDER BY x.rowid DESC LIMIT 1").bind(id).fetch_optional(&mut *conn).await?;
    match active {
        Some(run) => Ok(run),
        None => tree::wake(conn, id, exec, op).await,
    }
}
/// The Work takes no turn until it is resumed: its waits, its mail and what it handed out stay.
pub(super) async fn suspend(conn: &mut SqliteConnection, id: &str) -> Result<()> {
    sqlx::query("INSERT INTO work_suspensions VALUES(?,'operator_paused') ON CONFLICT(work) DO UPDATE SET reason=excluded.reason")
        .bind(id)
        .execute(&mut *conn)
        .await?;
    super::delegation::release_above(conn, id).await
}
/// manage_task(pause): the current Work pauses once the calls beside it are done, any other one now.
async fn pause(conn: &mut SqliteConnection, s: &Scope, id: Option<&str>) -> Result<Value> {
    let current = s.work.as_deref();
    let id = id.or(current).ok_or("no_active_work")?;
    tree::authorize(conn, s, id).await?;
    if current == Some(id) {
        return Ok(
            json!({"work_id":id,"proposal":"suspended","settlement":"after_original_batch"}),
        );
    }
    let open: bool = sqlx::query_scalar(
        "SELECT status IN('active','need_input','queued') FROM work_nodes WHERE id=?",
    )
    .bind(id)
    .fetch_one(&mut *conn)
    .await?;
    if !open {
        return Err("precondition_failed".into());
    }
    suspend(conn, id).await?;
    if super::delegation::is_record(conn, id).await? {
        return super::delegation::unchanged(conn, id, "suspended", Vec::new()).await;
    }
    Ok(json!({"work_id":id,"status":"suspended"}))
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
    if !crate::settings::get().tooling.subagents {
        return Err("subagent_admission_disabled".into());
    }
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
    // A worker that waits on its parent goes on with whatever its parent says, an answer by number or not.
    let status: String = sqlx::query_scalar("SELECT status FROM work_nodes WHERE id=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    if status == "need_input" {
        tree::wake(conn, id, exec, op).await?;
    }
    Ok(json!({"work_id":id,"message_id":key.to_string()}))
}
/// Claim only inputs already delivered to this model turn. An answer to what this Work asked is an
/// input of it as well when the call names it: what else was said there becomes a Work of its own.
async fn start(
    conn: &mut SqliteConnection,
    cfg: &Config,
    s: &Scope,
    exec: &str,
    op: &str,
    goal: &str,
    requested: Option<i64>,
) -> Result<Value> {
    if s.child {
        return Err("delegated worker already owns its Work".into());
    }
    let response: Option<String> = sqlx::query_scalar(
        "SELECT logical FROM model_tool_intents WHERE execution=? AND operation_id=?",
    )
    .bind(exec)
    .bind(op)
    .fetch_optional(&mut *conn)
    .await?;
    // What the recipient of a private notice asks for in its turn is theirs.
    let recipient = crate::runtime::acting::recipient(conn, exec).await?;
    let person = recipient.map_or_else(|| s.principal.clone(), |(person, _)| person);
    let inputs: Vec<(i64, bool)> = sqlx::query_as(
        "SELECT i.event, NOT EXISTS (
             SELECT 1 FROM work_accept_sources a WHERE a.event=i.event
                 AND (a.response IS NULL OR a.response IS NOT ?1))
         FROM (SELECT event FROM main_inputs WHERE execution=?3 AND consumed
             AND NOT EXISTS(SELECT 1 FROM work_wait_routed r WHERE r.event=main_inputs.event)
             UNION SELECT event FROM work_wait_routed WHERE work=?5 AND event=?6) i
         JOIN events e ON e.id=i.event
         JOIN accepted_sources ok ON ok.event_id=i.event
         JOIN assignments actor ON actor.id=e.actor_stage AND actor.status='active'
         JOIN persons sender ON sender.id=e.raw_actor AND sender.enabled
         JOIN persons owner ON owner.id=?2 AND owner.enabled
         WHERE e.entry_id=?4
             AND coalesce(sender.current_root,sender.id)=coalesce(owner.current_root,owner.id)
             AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=i.event)
         ORDER BY i.event",
    )
    .bind(&response)
    .bind(&person)
    .bind(exec)
    .bind(&s.entry)
    .bind(&s.work)
    .bind(requested)
    .fetch_all(&mut *conn)
    .await?;
    if requested.is_some_and(|id| !inputs.iter().any(|(event, _)| id == *event)) {
        return Err(super::delegation::Refused::new(
            "independent_work_source_invalid",
            "请选择本轮已收到的本人请求",
        )
        .into());
    }
    let mut choices = inputs.iter().filter_map(|&(id, available)| {
        (available && requested.is_none_or(|want| want == id)).then_some(id)
    });
    let event = choices.next();
    if choices.next().is_some() {
        return Err(super::delegation::Refused::new(
            "work_input_event_required",
            "本轮有多条请求，请用 event_id 指明委托",
        )
        .into());
    }
    let queued = s.work.is_some();
    if event.is_none()
        && let Some(id) = &s.work
        && unnamed(conn, id, requested).await?
    {
        update(conn, s, exec, None, Some(nonblank(goal, "goal")?), None).await?;
        return Ok(json!({"work_id":id,"attached":true,"queued":false,"status":"running"}));
    }
    if event.is_none() && (queued || requested.is_some() || !inputs.is_empty()) {
        return Err(super::delegation::Refused::new(
            "work_already_active_use_update",
            "本轮请求已有任务；用 manage_task(update) 改写目标",
        )
        .into());
    }
    let theirs = Scope {
        principal: if event.is_some() {
            person
        } else {
            s.principal.clone()
        },
        entry: s.entry.clone(),
        work: s.work.clone(),
        child: s.child,
    };
    let id = tree::create(
        conn,
        cfg,
        exec,
        &theirs,
        nonblank(goal, "goal")?,
        None,
        queued,
    )
    .await?;
    if let Some(event) = event {
        sqlx::query("INSERT INTO work_accept_sources(event,work,response) VALUES(?,?,?)")
            .bind(event)
            .bind(&id)
            .bind(response)
            .execute(&mut *conn)
            .await?;
    }
    if queued {
        tree::wake(conn, &id, exec, op).await?;
    } else {
        tree::attach(conn, &id, exec, op, "accept").await?;
    }
    Ok(json!({"work_id":id,"attached":!queued,"queued":queued}))
}
/// Whether the Host admitted this Work for the request and nobody has named its goal. Upstream lets
/// the model's own start name it then, instead of refusing or accepting a second Work.
async fn unnamed(conn: &mut SqliteConnection, id: &str, requested: Option<i64>) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM work_accept_sources a JOIN work_nodes w ON w.id=a.work
         WHERE a.work=?1 AND a.admission='host' AND w.goal='' AND (?2 IS NULL OR a.event=?2))",
    )
    .bind(id)
    .bind(requested)
    .fetch_one(conn)
    .await?)
}
/// A notice's turn and a wake have their Work from the start, named by what began them (upstream
/// `admit_background_turn_work` and `_dispatch`); the model's own start is refused there.
pub(crate) async fn open(
    conn: &mut SqliteConnection,
    cfg: &Config,
    exec: &str,
    goal: &str,
) -> Result<String> {
    let actor: String = sqlx::query_scalar("SELECT origin FROM executions WHERE id=?")
        .bind(exec)
        .fetch_one(&mut *conn)
        .await?;
    let s = tree::scope(conn, exec, &actor, true).await?;
    let id = tree::create(conn, cfg, exec, &s, goal, None, false).await?;
    tree::attach(conn, &id, exec, "open", "accept").await?;
    Ok(id)
}
/// #577: the Host admits a private request into a Work before its first batch that does more than
/// send, in the writer that pairs the batch. The Work, its root and its occurrence stay the
/// original input's through any crash and redelivery.
pub(crate) async fn admit(
    conn: &mut SqliteConnection,
    cfg: &Config,
    exec: &str,
    actor: &str,
    event: i64,
) -> Result<String> {
    let s = tree::scope(conn, exec, actor, true).await?;
    let id = tree::create(conn, cfg, exec, &s, "", None, false).await?;
    sqlx::query("INSERT INTO work_accept_sources(event,work,admission) VALUES(?,?,'host')")
        .bind(event)
        .bind(&id)
        .execute(&mut *conn)
        .await?;
    tree::attach(conn, &id, exec, &format!("admit:{event}"), "accept").await?;
    Ok(id)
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
    let mut told = tree::detail(conn, s, id).await?;
    if matches!(told["status"].as_str(), Some("queued" | "waiting_external")) {
        // The Work this turn is in: it is running, as its start said.
        told["status"] = json!("running");
    }
    Ok(told)
}
/// Whether `id` is a worker of Yuki's own that this turn may take up again: one under its Work, or with no
/// Work of its own any the same person started here.
async fn subtask(conn: &mut SqliteConnection, s: &Scope, id: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "WITH RECURSIVE above(id) AS(SELECT parent FROM work_nodes WHERE id=?1
        UNION SELECT w.parent FROM work_nodes w JOIN above a ON w.id=a.id)
        SELECT EXISTS(SELECT 1 FROM above WHERE id IS NOT NULL AND (?2 IS NULL OR id=?2))",
    )
    .bind(id)
    .bind(s.work.as_deref())
    .fetch_one(conn)
    .await?)
}
/// A subtask goes on under its own goal, its ancestors as they are; only a cancelled one is over for good
/// (upstream `manage_subtask`).
async fn resume_subtask(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    op: &str,
    id: &str,
    text: Option<&str>,
) -> Result<Value> {
    tree::authorize(conn, s, id).await?;
    let status: String = sqlx::query_scalar("SELECT status FROM work_nodes WHERE id=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    if status == "cancelled" {
        return Err("subagent_not_resumable".into());
    }
    if !current_session(conn, id).await? {
        return Err("subagent_not_owned".into());
    }
    let mut resumed = match text.filter(|text| !text.trim().is_empty()) {
        Some(text) => steer(conn, s, id, exec, op, text).await?,
        None => {
            let run = take_up(conn, id, exec, op).await?;
            json!({"work_id":id,"execution":run})
        }
    };
    resumed["status"] = json!("queued");
    Ok(resumed)
}
/// manage_task(resume) wakes a task: any other one of the person's here, never the current one.
async fn resume(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    op: &str,
    id: Option<&str>,
    text: Option<&str>,
) -> Result<Value> {
    if let Some(id) = id
        && subtask(conn, s, id).await?
    {
        return resume_subtask(conn, s, exec, op, id, text).await;
    }
    if s.work.is_some() && id.is_none_or(|id| s.work.as_deref() == Some(id)) {
        return Err("resume_requires_neutral_foreground".into());
    }
    let id = id.ok_or("resume_work_not_authorized")?;
    if !resumable(conn, id).await? {
        return Err("resume_work_not_authorized".into());
    }
    tree::authorize(conn, s, id)
        .await
        .map_err(|_| "resume_work_not_authorized")?;
    // Only a wake: what the person said goes over by its event_id.
    let run = take_up(conn, id, exec, op).await?;
    Ok(json!({"id":id,"work_id":id,"execution":run,"status":"queued","input_delivered":false}))
}
/// Whether the root `id` is open or failed, in the session its conversation is in now.
async fn resumable(conn: &mut SqliteConnection, id: &str) -> Result<bool> {
    Ok(sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT 1 FROM work_nodes w WHERE w.id=? AND w.parent IS NULL
         AND w.status NOT IN('completed','cancelled'))",
    )
    .bind(id)
    .fetch_one(&mut *conn)
    .await?
        && current_session(conn, id).await?)
}
/// Whether the Work belongs to the session its conversation is in now.
async fn current_session(conn: &mut SqliteConnection, id: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT NOT EXISTS(SELECT 1 FROM work_nodes w JOIN work_admin_metadata m ON m.work=w.id
         JOIN main_windows v ON v.conversation=w.entry WHERE w.id=? AND m.generation<>v.generation)",
    )
    .bind(id)
    .fetch_one(conn)
    .await?)
}
/// manage_task(resume, event_id): the person's message of this very turn becomes the other task's input,
/// whole, or in a private chat the part in `text`. One message goes whole to a task once, however often
/// it is asked for (upstream `forward_input`).
async fn hand_over(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    op: &str,
    id: &str,
    event: i64,
    text: Option<&str>,
) -> Result<Value> {
    const REFUSED: &str = "resume_work_not_authorized";
    if s.child || text.is_some_and(|text| text.trim().is_empty()) {
        return Err(REFUSED.into());
    }
    let said: Option<(String, bool)> = sqlx::query_as(
        "SELECT e.envelope,d.scope='private' FROM main_inputs i JOIN events e ON e.id=i.event
         JOIN entries d ON d.id=e.entry_id
         JOIN accepted_sources ok ON ok.event_id=i.event
         JOIN assignments actor ON actor.id=e.actor_stage AND actor.status='active'
         JOIN persons sender ON sender.id=e.raw_actor AND sender.enabled
         JOIN persons owner ON owner.id=?1 AND owner.enabled
         WHERE i.execution=?2 AND i.consumed AND i.event=?3 AND e.entry_id=?4
             AND coalesce(sender.current_root,sender.id)=coalesce(owner.current_root,owner.id)
             AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=i.event)",
    )
    .bind(&s.principal)
    .bind(exec)
    .bind(event)
    .bind(&s.entry)
    .fetch_optional(&mut *conn)
    .await?;
    let (envelope, private) = said.ok_or(REFUSED)?;
    if s.work.as_deref() == Some(id) {
        return Err("work_already_active_use_update".into());
    }
    tree::authorize(conn, s, id).await.map_err(|_| REFUSED)?;
    let body = match text {
        Some(text) => text.to_owned(),
        None => crate::runtime::main::event_text(&envelope)?,
    };
    let key = match text {
        Some(_) => op.to_owned(),
        None => format!("resume:{id}:{event}"),
    };
    let prior: Option<i64> = sqlx::query_scalar(
        "SELECT id FROM work_mail WHERE work=? AND origin_execution=? AND source_key=?",
    )
    .bind(id)
    .bind(exec)
    .bind(&key)
    .fetch_optional(&mut *conn)
    .await?;
    let input = match prior {
        Some(input) => input,
        None => {
            // A part of a message goes to an open task of a private chat; a moved task is told where it is.
            let open: bool = sqlx::query_scalar(
                "SELECT (?2 OR status<>'failed')
                 AND NOT EXISTS(SELECT 1 FROM personal_work_moves m WHERE m.work=work_nodes.id)
                 FROM work_nodes WHERE id=?1",
            )
            .bind(id)
            .bind(text.is_none())
            .fetch_one(&mut *conn)
            .await?;
            if !open || (text.is_some() && !private) || !resumable(conn, id).await? {
                return Err(REFUSED.into());
            }
            let input = mailbox::put(conn, id, exec, &key, "instruction", &body, None).await?;
            // Bound to the message itself, so that erasing it erases what was handed over.
            sqlx::query("INSERT OR IGNORE INTO work_wait_mail(mail,source_event) VALUES(?,?)")
                .bind(input)
                .bind(event)
                .execute(&mut *conn)
                .await?;
            sqlx::query("INSERT OR IGNORE INTO work_sources(work,event) VALUES(?,?)")
                .bind(id)
                .bind(event)
                .execute(&mut *conn)
                .await?;
            sqlx::query("DELETE FROM work_user_questions WHERE work=?")
                .bind(id)
                .execute(&mut *conn)
                .await?;
            let run = take_up(conn, id, exec, &key).await?;
            sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
                .bind(run)
                .bind(event)
                .execute(&mut *conn)
                .await?;
            input
        }
    };
    Ok(json!({"id":id,"work_id":id,"status":"queued","input_id":input,"event_id":event}))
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
    let record = match request {
        Request::Get { id, .. }
        | Request::Message {
            child: Some(id), ..
        }
        | Request::Resume {
            id: Some(id),
            event_id: None,
            ..
        } => super::delegation::is_record(conn, id).await?,
        Request::Stop { id, .. } | Request::Release { id } => match id.as_deref().or(current) {
            Some(id) => super::delegation::is_record(conn, id).await?,
            None => false,
        },
        _ => false,
    };
    if let Request::Stop {
        id: Some(id),
        cancel: true,
        ..
    }
    | Request::Resume { id: Some(id), .. } = request
    {
        super::abandon::unchanged(conn, exec, id).await?;
    }
    match request {
        Request::Get {
            id,
            messages,
            timeline,
            limit,
            cursor,
        } => {
            let theirs;
            let (s, asked) = match tree::within(conn, s, id).await {
                Ok(true) => (s, s),
                Ok(false) => return tree::outline(conn, id).await,
                Err(denied) => {
                    // The person's own, asked about from another of their private conversations.
                    if let Some(own) =
                        crate::host::personal::moves::elsewhere(conn, s, exec, id).await?
                    {
                        theirs = own;
                        (&theirs, s)
                    } else {
                        return super::abandon::overview(conn, exec, id)
                            .await?
                            .ok_or(denied);
                    }
                }
            };
            if *timeline {
                let mut detail = tree::detail(conn, s, id).await?;
                if !record {
                    return Err("timeline_requires_delegation".into());
                }
                let mut card =
                    super::delegation::card(conn, exec, id, *limit, cursor.as_deref()).await?;
                let page = card["timeline"].take();
                let marked = page.as_array().is_some_and(|events| {
                    events
                        .iter()
                        .any(|event| event["result"] == true && !event["payload"].is_null())
                });
                let next = card["next_cursor"].take();
                detail["timeline"] = json!({"events":page,"next_cursor":next});
                if marked {
                    detail["result"] = Value::Null;
                } else if !card["after_result"].is_null() {
                    detail["result"] = json!({"text":detail["result"],"state":detail["status"]});
                }
                detail["card"] = card;
                detail["view"] = json!("timeline");
                return Ok(detail);
            }
            let view = if *messages {
                View::Messages(*limit, cursor.as_deref())
            } else {
                View::Summary(*limit)
            };
            let mut detail = progress::read(conn, s, exec, id, view).await?;
            if record && !*messages && detail["progress_available"] != false {
                detail["delegation"] = super::delegation::card(conn, exec, id, None, None).await?;
            }
            if let Some((moved, places)) =
                crate::host::personal::moves::offered(conn, asked, exec, id).await?
            {
                detail["move"] = moved;
                detail["destinations"] = places;
            }
            Ok(detail)
        }
        Request::Release { id } => {
            let id = id
                .as_deref()
                .or(current)
                .filter(|_| record)
                .ok_or_else(|| {
                    super::delegation::Refused::new("not_a_delegation", "只有委派记录可以交还")
                })?;
            super::delegation::stop(conn, s, exec, op, id, "released", "released").await
        }
        Request::Resume {
            id: Some(id),
            text,
            event_id: None,
        } if record => super::delegation::resume(conn, s, exec, op, id, text.as_deref()).await,
        Request::Agents { device } => {
            // Whoever the turn acts for sees their own computers.
            let person = crate::runtime::acting::person(conn, exec).await?;
            let person = person.map_or_else(|| s.principal.clone(), |person| person.root);
            crate::host::personal::chat::agents(conn, &person, device.as_deref()).await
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
        Request::Start { goal, event_id } => start(conn, cfg, s, exec, op, goal, *event_id).await,
        Request::Update { id, goal, note } => {
            update(conn, s, exec, id.as_deref(), goal.as_deref(), note.as_ref()).await
        }
        Request::Finish { id, result } => {
            if current.is_some() && id.as_deref().is_some_and(|id| Some(id) != current) {
                return Err("work_target_not_current".into());
            }
            propose(conn, s, exec, op, "completed", result).await
        }
        Request::Stop { id, reason, cancel } => {
            let id = id.as_deref().or(current).ok_or("original Work required")?;
            let status = if *cancel { "cancelled" } else { "failed" };
            stop(conn, s, id, exec, op, status, reason).await
        }
        Request::Pause { id } => pause(conn, s, id.as_deref()).await,
        Request::Move {
            id,
            target,
            previous,
        } => {
            crate::host::personal::moves::change(
                conn,
                s,
                exec,
                id.as_deref(),
                target.as_deref(),
                previous.as_deref(),
            )
            .await
        }
        Request::Resume {
            id: Some(id),
            text,
            event_id: Some(event),
        } => hand_over(conn, s, exec, op, id, *event, text.as_deref()).await,
        Request::Resume { id, text, .. } => {
            resume(conn, s, exec, op, id.as_deref(), text.as_deref()).await
        }
        Request::Wait(proposal) => super::wait::propose(conn, s, exec, op, proposal).await,
        Request::Subtask {
            goal,
            context,
            acceptance,
            files,
            delegation: Some(spec),
        } => {
            let brief = json!({"context":context,"acceptance":acceptance,"files":files});
            super::delegation::start(conn, cfg, s, exec, op, goal, &brief, spec).await
        }
        Request::Subtask {
            goal,
            context,
            acceptance,
            files,
            delegation: None,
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
            answer,
            mode,
            ..
        } if record => {
            super::delegation::message(
                conn,
                s,
                exec,
                op,
                id,
                text,
                reply_to.as_deref(),
                answer.as_ref(),
                mode.as_deref(),
            )
            .await
        }
        Request::Message {
            answer: Some(_), ..
        }
        | Request::Message { mode: Some(_), .. } => Err(super::delegation::Refused::new(
            "not_a_delegation",
            "answer 与 mode 只用于委派记录",
        )
        .into()),
        Request::Message {
            child: Some(id),
            text,
            reply_to,
            ..
        } => to_child(conn, s, exec, op, id, text, reply_to.as_deref()).await,
    }
}
