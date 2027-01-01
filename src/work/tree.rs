use super::mailbox;
use crate::{
    Result,
    identity::new_id,
    runtime::{effects, execution, main::Config},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub struct Scope {
    pub principal: String,
    pub entry: String,
    pub work: Option<String>,
    pub child: bool,
}
pub async fn scope(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    write: bool,
) -> Result<Scope> {
    effects::authorize(conn, exec, actor, write).await?;
    let (principal,entry):(String,String)=sqlx::query_as("WITH RECURSIVE lineage(id,n) AS (SELECT ?,0 UNION ALL SELECT o.parent,l.n+1 FROM lineage l JOIN executions x ON x.id=l.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL)
      SELECT coalesce(x.original_actor,x.origin),coalesce(e.entry_id,o.conversation) FROM lineage l JOIN executions x ON x.id=l.id LEFT JOIN events e ON e.id=x.source LEFT JOIN main_origins o ON o.ref=x.origin ORDER BY l.n DESC LIMIT 1")
       .bind(exec).fetch_one(&mut *conn).await?;
    let (work,child):(Option<String>,bool)=sqlx::query_as("SELECT x.work_id,coalesce(o.kind='child',0) FROM executions x LEFT JOIN main_origins o ON o.ref=x.origin WHERE x.id=?").bind(exec).fetch_one(conn).await?;
    Ok(Scope {
        principal,
        entry,
        work,
        child,
    })
}
pub(super) fn tick() -> Result<i64> {
    Ok(i64::try_from(
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_millis(),
    )?)
}
/// The Work is not there, or not this source's to use: the two are not told apart.
pub(super) const DENIED: &str = "work_not_found_or_not_authorized";
pub(super) fn denied() -> crate::Error {
    crate::tools::contract::Refusal::new(
        DENIED,
        "id 对应的任务不存在或无权操作；先用 get_tasks 查看。",
    )
    .into()
}
/// Whether the turn may act on a Work it can see. A worker sees every Work its Main sees, and acts on its own
/// branch only (upstream `WorkQueries._query`).
pub(super) async fn within(conn: &mut SqliteConnection, s: &Scope, target: &str) -> Result<bool> {
    let found:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_nodes w JOIN executions owner ON owner.id=w.owner_execution WHERE w.id=? AND w.entry=? AND w.principal=? AND w.goal IS NOT NULL
        AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=owner.source OR i.source IN(SELECT event FROM main_dependencies WHERE execution=owner.id)))")
        .bind(target).bind(&s.entry).bind(&s.principal).fetch_one(&mut *conn).await?;
    if !found {
        return Err(denied());
    }
    if !s.child {
        return Ok(true);
    }
    Ok(sqlx::query_scalar("WITH RECURSIVE tree(id) AS(SELECT ? UNION SELECT w.id FROM work_nodes w JOIN tree t ON w.parent=t.id) SELECT EXISTS(SELECT 1 FROM tree WHERE id=?)")
            .bind(&s.work).bind(target).fetch_one(conn).await?)
}
pub async fn authorize(conn: &mut SqliteConnection, s: &Scope, target: &str) -> Result<()> {
    if !within(conn, s, target).await? {
        return Err("worker cannot manage a foreign branch".into());
    }
    Ok(())
}
/// What a worker reads of a Work outside its branch: what it is, not what was done or said in it.
pub(super) async fn outline(conn: &mut SqliteConnection, id: &str) -> Result<Value> {
    let r = sqlx::query(&format!(
        "SELECT root,parent,goal,{} AS status,revision FROM work_nodes JOIN personal_work_revisions r ON r.work=id WHERE id=?",
        shown()
    ))
    .bind(id)
    .fetch_one(conn)
    .await?;
    Ok(
        json!({"id":id,"work_id":id,"revision":r.try_get::<i64,_>("revision")?,"root_work_id":r.try_get::<String,_>("root")?,
        "parent_work_id":r.try_get::<Option<String>,_>("parent")?,"goal":r.try_get::<String,_>("goal")?,
        "status":r.try_get::<String,_>("status")?,"progress_available":false,"progress_reason":"original_private_source_not_authorized"}),
    )
}
pub(super) async fn provenance(
    conn: &mut SqliteConnection,
    work: &str,
    source: &str,
) -> Result<()> {
    sqlx::query("INSERT OR IGNORE INTO work_sources(work,event) SELECT ?1,id FROM events WHERE id IN(SELECT source FROM executions WHERE id=?2 UNION SELECT event FROM main_dependencies WHERE execution=?2)").bind(work).bind(source).execute(conn).await?;
    Ok(())
}
/// The state of a row of `work_nodes` as a reader is told it, by upstream's names (work_schema_v1.py `WORK_STATES`,
/// work_control.py `task_view`): running, queued behind its next run, or waiting for what is named. What an error stopped has failed: nothing goes on
/// by itself, and it can be resumed or given up, whether its request ended for good or its run was cut off.
pub(super) fn shown() -> String {
    format!(
        "CASE WHEN status IN('active','need_input','queued') AND EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=work_nodes.id) THEN 'suspended'
          WHEN {} THEN 'failed'
          WHEN status='need_input' THEN CASE WHEN parent IS NULL THEN 'waiting_user' ELSE 'waiting_parent' END
          WHEN status='active' THEN CASE
           WHEN EXISTS(SELECT 1 FROM work_waits a WHERE a.work=work_nodes.id AND a.state IN('armed','proposed')) THEN 'waiting_external'
           ELSE coalesce((SELECT CASE e.state WHEN 'pending' THEN 'queued' WHEN 'held' THEN 'suspended' END FROM work_runs n
            JOIN executions e ON e.id=n.execution WHERE n.work=work_nodes.id ORDER BY n.rowid DESC LIMIT 1),'running') END
          ELSE status END",
        crate::runtime::main::watchdog::stopped_work("work_nodes.id")
    )
}
pub async fn detail(conn: &mut SqliteConnection, s: &Scope, id: &str) -> Result<Value> {
    authorize(conn, s, id).await?;
    let r = sqlx::query(&format!("SELECT id,root,parent,goal,{} AS status,note,summary,revision FROM work_nodes JOIN personal_work_revisions r ON r.work=id WHERE id=?",shown()))
            .bind(id)
            .fetch_one(&mut *conn)
            .await?;
    let receipts=sqlx::query("SELECT a.rowid AS sequence,a.execution,a.ref,a.kind,(SELECT CASE WHEN o.action='external' THEN o.target ELSE o.action END FROM operations o WHERE o.namespace=a.execution AND o.operation_id=a.ref) AS tool FROM work_activities a JOIN executions x ON x.id=a.execution WHERE a.work=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source OR i.source IN(SELECT event FROM main_dependencies WHERE execution=x.id)) ORDER BY a.rowid DESC LIMIT 32")
        .bind(id).fetch_all(&mut *conn).await?;
    let mut activity = Vec::new();
    for item in receipts {
        activity.push(json!({"sequence":item.try_get::<i64,_>("sequence")?,"execution":item.try_get::<String,_>("execution")?,
            "operation":item.try_get::<String,_>("ref")?,"tool":item.try_get::<Option<String>,_>("tool")?,"state":item.try_get::<String,_>("kind")?}));
    }
    Ok(
        json!({"work_id":id,"revision":r.try_get::<i64,_>("revision")?,"root_work_id":r.try_get::<String,_>("root")?,"parent_work_id":r.try_get::<Option<String>,_>("parent")?,"goal":r.try_get::<Option<String>,_>("goal")?,
        "status":r.try_get::<String,_>("status")?,"context_note":r.try_get::<Option<String>,_>("note")?.as_deref().map(serde_json::from_str::<Value>).transpose()?,"result":r.try_get::<Option<String>,_>("summary")?,"recent_activity":activity}),
    )
}
/// Accepts a Work. Its goal is empty only when the Host admits it for a request.
pub async fn create(
    conn: &mut SqliteConnection,
    cfg: &Config,
    exec: &str,
    s: &Scope,
    goal: &str,
    parent: Option<&str>,
    queued: bool,
) -> Result<String> {
    let id = new_id(conn).await?;
    let (root, budget, profile) = if let Some(parent) = parent {
        authorize(conn, s, parent).await?;
        sqlx::query_as::<_,(String,String,String)>("SELECT root,budget,profile FROM work_nodes WHERE id=? AND status IN('active','need_input')").bind(parent).fetch_one(&mut *conn).await?
    } else {
        (
            id.clone(),
            sqlx::query_scalar("SELECT root FROM budget_members WHERE execution=?")
                .bind(exec)
                .fetch_one(&mut *conn)
                .await?,
            serde_json::to_string(cfg)?,
        )
    };
    sqlx::query("INSERT INTO work_nodes(id,root,parent,owner_execution,principal,entry,budget,profile,goal,status,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)")
        .bind(&id).bind(root).bind(parent).bind(exec).bind(&s.principal).bind(&s.entry).bind(budget).bind(profile).bind(goal).bind(if queued{"queued"}else{"active"}).bind(tick()?).execute(&mut *conn).await?;
    provenance(conn, &id, exec).await?;
    Ok(id)
}
pub async fn attach(
    conn: &mut SqliteConnection,
    work: &str,
    exec: &str,
    key: &str,
    kind: &str,
) -> Result<()> {
    execution::attach(conn, exec, work).await?;
    sqlx::query("INSERT INTO work_runs VALUES(?,?,?,?)")
        .bind(exec)
        .bind(work)
        .bind(key)
        .bind(kind)
        .execute(conn)
        .await?;
    Ok(())
}

pub async fn wake(
    conn: &mut SqliteConnection,
    work: &str,
    manager: &str,
    occurrence: &str,
) -> Result<String> {
    if let Some(exec) =
        sqlx::query_scalar("SELECT execution FROM work_runs WHERE work=? AND occurrence=?")
            .bind(work)
            .bind(occurrence)
            .fetch_optional(&mut *conn)
            .await?
    {
        return Ok(exec);
    }
    let stopped = crate::runtime::main::watchdog::stopped(conn, work).await?;
    // #712: a finish the Work deferred is superseded by the run woken after it; that run's own
    // finish is the one that commits.
    sqlx::query("DELETE FROM work_deferred_completions WHERE work=?")
        .bind(work)
        .execute(&mut *conn)
        .await?;
    let r=sqlx::query("SELECT owner_execution,parent,entry,budget,profile,goal FROM work_nodes WHERE id=? AND goal IS NOT NULL").bind(work).fetch_one(&mut *conn).await?;
    let cfg: Config = serde_json::from_str(r.try_get("profile")?)?;
    let delegated = r.try_get::<Option<String>, _>("parent")?.is_some();
    let registration = crate::runtime::main::Action::Register {
        kind: if delegated {
            "child".into()
        } else {
            "work".into()
        },
        id: format!("work:{work}:{manager}"),
        conversation: r.try_get("entry")?,
        parent: Some(manager.into()),
    };
    let asked = super::unnamed::instruction(conn, work, r.try_get("goal")?).await?;
    let exec = crate::runtime::main::delegate(conn, &cfg, registration, occurrence, &asked).await?;
    if let Some(told) = super::schedule::due::resumed(conn, work, tick()?).await? {
        // The Work's own context says its goal as it is now, so what the run is asked does not repeat it.
        sqlx::query("UPDATE main_turns SET material=json_set(material,'$.context',json_array(json(?)),'$.text','继续原 Work。') WHERE execution=?")
            .bind(told.to_string())
            .bind(&exec)
            .execute(&mut *conn)
            .await?;
    }
    sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,id FROM events WHERE id IN (SELECT source FROM executions WHERE id=?2 UNION SELECT event FROM main_dependencies WHERE execution=?2)").bind(&exec).bind(r.try_get::<String,_>("owner_execution")?).execute(&mut *conn).await?;
    sqlx::query("UPDATE budget_members SET root=? WHERE execution=? AND NOT EXISTS(SELECT 1 FROM activations WHERE execution=?)").bind(r.try_get::<String,_>("budget")?).bind(&exec).bind(&exec).execute(&mut *conn).await?;
    sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?,event FROM work_sources WHERE work=?").bind(&exec).bind(work).execute(&mut *conn).await?;
    // Inherit the entire frozen execution view from the original parent, including hidden schemas.
    sqlx::query("INSERT INTO execution_tool_views SELECT ?,revision,code_projection,page_budget,storage_quota,timezone FROM execution_tool_views WHERE execution=? ON CONFLICT(execution) DO NOTHING").bind(&exec).bind(r.try_get::<String,_>("owner_execution")?).execute(&mut *conn).await?;
    sqlx::query("INSERT OR IGNORE INTO main_processor_bindings SELECT ?,plugin,revision,deployment FROM main_processor_bindings WHERE execution=?").bind(&exec).bind(r.try_get::<String,_>("owner_execution")?).execute(&mut *conn).await?;
    attach(
        conn,
        work,
        &exec,
        occurrence,
        if delegated { "child" } else { "resume" },
    )
    .await?;
    unread(conn, work, &exec).await?;
    // Why it had failed is over with that.
    sqlx::query("UPDATE work_admin_metadata SET reason=NULL WHERE work=?1 AND EXISTS(SELECT 1 FROM work_nodes WHERE id=?1 AND status='failed')")
        .bind(work)
        .execute(&mut *conn)
        .await?;
    // One that failed and stayed open has changed as well: whoever read it before has not read this.
    sqlx::query("UPDATE personal_work_revisions SET revision=revision+1 WHERE work=?1 AND ?2 AND EXISTS(SELECT 1 FROM work_nodes WHERE id=?1 AND status='active')")
        .bind(work)
        .bind(stopped)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE work_nodes SET status='active',updated=? WHERE id=?")
        .bind(tick()?)
        .bind(work)
        .execute(conn)
        .await?;
    Ok(exec)
}
/// What an ended run of `work` had put into a request no provider took is said to `run` (oracle: it stays `staged`):
/// the messages, which the run's own first words already hold, and the private mail.
pub(crate) async fn unread(conn: &mut SqliteConnection, work: &str, run: &str) -> Result<()> {
    sqlx::query(
        "UPDATE main_inputs SET execution=?2,consumed=0,asked=NULL WHERE consumed AND asked IN(SELECT logical FROM unread_requests WHERE work=?1)
         AND event IS NOT (SELECT source FROM executions WHERE id=main_inputs.execution)
         AND event NOT IN(SELECT source FROM invalidated_sources)",
    )
    .bind(work)
    .bind(run)
    .execute(&mut *conn)
    .await?;
    sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT execution,event FROM main_inputs WHERE execution=?")
        .bind(run)
        .execute(&mut *conn)
        .await?;
    sqlx::query(
        "UPDATE work_consumption SET watermark=min(watermark,coalesce((SELECT min(r.mail_before) FROM unread_requests u
          JOIN model_requests r ON r.id=u.logical WHERE u.work=?1),watermark)) WHERE work=?1",
    )
    .bind(work)
    .execute(&mut *conn)
    .await?;
    // It is given back once.
    sqlx::query("UPDATE model_requests SET mail_before=NULL WHERE mail_before IS NOT NULL AND id IN(SELECT logical FROM unread_requests WHERE work=?)")
        .bind(work)
        .execute(conn)
        .await?;
    Ok(())
}
pub async fn terminal(
    conn: &mut SqliteConnection,
    id: &str,
    exec: &str,
    key: &str,
    status: &str,
    summary: &str,
) -> Result<()> {
    let row = sqlx::query("SELECT parent,status FROM work_nodes WHERE id=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    // A failed Work may still be given up; nothing else moves an ended one.
    match row.try_get::<&str, _>("status")? {
        "completed" | "cancelled" => return Ok(()),
        "failed" if status != "cancelled" => return Ok(()),
        _ => {}
    }
    sqlx::query(
        "UPDATE work_nodes SET status=?,summary=?,updated=?,terminal_operation=? WHERE id=?",
    )
    .bind(status)
    .bind(summary)
    .bind(tick()?)
    .bind(key)
    .bind(id)
    .execute(&mut *conn)
    .await?;
    if status == "cancelled" {
        // Why it was given up, not why it had stopped before.
        sqlx::query("UPDATE work_admin_metadata SET reason=? WHERE work=?")
            .bind(summary)
            .bind(id)
            .execute(&mut *conn)
            .await?;
    }
    sqlx::query("DELETE FROM work_deferred_completions WHERE work=?")
        .bind(id)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT OR IGNORE INTO work_activities(work,execution,kind,ref) SELECT ?,o.namespace,o.state,o.operation_id FROM operations o JOIN work_runs r ON r.execution=o.namespace WHERE r.work=? AND o.state!='intent'").bind(id).bind(id).execute(&mut *conn).await?;
    provenance(conn, id, exec).await?;
    if status != "need_input"
        && let Some(parent) = row.try_get::<Option<String>, _>("parent")?
    {
        let mail = mailbox::put(conn, &parent, exec, key, "child_terminal", summary, None).await?;
        // This notification and its boundary are published by the same writer.
        // A cancellation or refused prompt has no settling event of its own.
        sqlx::query(
            "INSERT INTO work_result_boundaries(work,terminal_operation,through_event,settled_by,mail,status)
             SELECT d.work,?2,coalesce(e.sequence,
                (SELECT max(sequence) FROM work_delegation_events WHERE work=d.work),0),e.sequence,?3,?4
             FROM work_delegations d LEFT JOIN work_delegation_events e ON e.work=d.work
                AND e.kind||':'||e.work||':'||e.event_key=?2 AND NOT e.late
             WHERE d.work=?1 ON CONFLICT(work,terminal_operation) DO NOTHING",
        )
        .bind(id)
        .bind(key)
        .bind(mail)
        .bind(status)
        .execute(&mut *conn)
        .await?;
    }
    Ok(())
}
