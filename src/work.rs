mod abandon;
mod control;
pub mod delegation;
mod evidence;
pub(crate) mod failed;
mod handling;
pub mod legacy;
mod mailbox;
pub(crate) mod management;
mod note;
pub(crate) mod personal;
mod progress;
pub(crate) mod questions;
pub mod schedule;
pub mod signal;
pub(crate) mod tree;
pub(crate) use tree::Scope;
pub(crate) mod unnamed;
pub(crate) mod wait;
use crate::{
    Result,
    runtime::{effects, main::Config},
    store::{Mutation, Store},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// One Work call from the model: get_tasks, manage_task, wait, start_subtask or message_task.
#[derive(Clone, Debug)]
pub enum Request {
    Get {
        id: String,
        messages: bool,
        timeline: bool,
        limit: Option<i64>,
        cursor: Option<String>,
    },
    List {
        parent: Option<String>,
        status: Option<String>,
        limit: Option<i64>,
        cursor: Option<String>,
    },
    /// The person's own computers and the agents on them, or one of the computers.
    Agents {
        device: Option<String>,
    },
    Start {
        goal: String,
        event_id: Option<i64>,
    },
    Update {
        id: Option<String>,
        goal: Option<String>,
        note: Option<Value>,
    },
    Finish {
        id: Option<String>,
        result: String,
    },
    /// fail, or cancel when `cancel` is set.
    Stop {
        id: Option<String>,
        reason: String,
        cancel: bool,
    },
    /// Its sends that name no place go to this private conversation of the person from now on.
    Move {
        id: Option<String>,
        target: Option<String>,
        previous: Option<String>,
    },
    /// The task and its own turns stop until a resume; what it waits for goes on.
    Pause {
        id: Option<String>,
    },
    /// With `event_id`, that message of this turn, or the part of it in `text`, is handed to the task.
    Resume {
        id: Option<String>,
        text: Option<String>,
        event_id: Option<i64>,
    },
    Wait(wait::Proposal),
    Subtask {
        goal: String,
        context: Option<Value>,
        acceptance: Option<Value>,
        files: Option<Value>,
        /// Present when a native agent runs it: the record is a delegation, never a Main.
        delegation: Option<delegation::Spec>,
    },
    /// To the named child, or to the parent when `child` is absent. A delegation record also
    /// takes an answer to one of its requests, or text steered into its session.
    Message {
        child: Option<String>,
        text: String,
        ask: bool,
        reply_to: Option<String>,
        answer: Option<Value>,
        mode: Option<String>,
    },
    /// Hand a delegation record's native session back.
    Release {
        id: Option<String>,
    },
}

pub struct Call {
    cfg: Config,
    exec: String,
    actor: String,
    op: String,
}
pub async fn perform(store: &Store, cfg: &Config, exec: &str, actor: &str, op: &str) -> Result<()> {
    store
        .write(Mutation::Work(Box::new(Call {
            cfg: cfg.clone(),
            exec: exec.into(),
            actor: actor.into(),
            op: op.into(),
        })))
        .await?;
    // A control the call issued goes out after its commit, never inside the writer (#637).
    delegation::kick(store);
    Ok(())
}
pub async fn apply(conn: &mut SqliteConnection, call: &Call) -> Result<Value> {
    let Call {
        cfg,
        exec,
        actor,
        op,
    } = call;
    effects::authorize(conn, exec, actor, false).await?;
    let row=sqlx::query("SELECT target,payload,state FROM operations WHERE namespace=? AND operation_id=? AND action='external'").bind(exec).bind(op).fetch_one(&mut *conn).await?;
    if row.try_get::<String, _>("state")? != "intent" {
        return effects::receipt(conn, exec, op).await;
    }
    let scope = tree::scope(conn, exec, actor, true).await?;
    let request = crate::tools::lower::stored(row.try_get("target")?, row.try_get("payload")?)?;
    sqlx::query("SAVEPOINT work_action")
        .execute(&mut *conn)
        .await?;
    let result = match &request {
        crate::tools::lower::Request::Schedule(r) => {
            schedule::action(conn, cfg, &scope, exec, r).await
        }
        crate::tools::lower::Request::Work(r) => abandon::run(conn, call, &scope, r).await,
        _ => Err("operation is not a Work call".into()),
    };
    let (status, body) = match result {
        Ok(v) => ("confirmed", v),
        Err(e) => {
            sqlx::query("ROLLBACK TO work_action")
                .execute(&mut *conn)
                .await?;
            let body = if let Some(refused) = e.downcast_ref::<delegation::Refused>() {
                refused.result()
            } else if let Some(refusal) = e.downcast_ref::<crate::tools::contract::Refusal>() {
                refusal.result()
            } else {
                json!({"error":e.to_string()})
            };
            ("failed", body)
        }
    };
    sqlx::query("RELEASE work_action")
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE operations SET state=?,result=? WHERE namespace=? AND operation_id=? AND state='intent'").bind(status).bind(body.to_string()).bind(exec).bind(op).execute(&mut *conn).await?;
    effects::receipt(conn, exec, op).await
}

pub(crate) use control::{admit, open};
pub async fn bound(conn: &mut SqliteConnection, exec: &str) -> Result<Option<String>> {
    Ok(
        sqlx::query_scalar("SELECT work FROM work_runs WHERE execution=?")
            .bind(exec)
            .fetch_optional(conn)
            .await?,
    )
}
pub async fn context(conn: &mut SqliteConnection, exec: &str) -> Result<Value> {
    let Some(id) = bound(conn, exec).await? else {
        let mut idle = json!({"state":"no_active_work","state_scope":"current_activation"});
        if let Value::Object(recent) = unnamed::recent(conn, exec).await? {
            for (name, fact) in recent {
                idle[name] = fact;
            }
        }
        return Ok(idle);
    };
    let row=sqlx::query("SELECT w.id,w.root,w.parent,w.goal,w.note,w.status,r.kind FROM work_nodes w JOIN work_runs r ON r.work=w.id WHERE r.execution=? AND w.goal IS NOT NULL")
        .bind(exec).fetch_one(&mut *conn).await?;
    let mut context = json!({"state_scope":"current_activation","work_id":id,"root_work_id":row.try_get::<String,_>("root")?,"parent_work_id":row.try_get::<Option<String>,_>("parent")?,"goal":row.try_get::<String,_>("goal")?,
        "kind":row.try_get::<String,_>("kind")?,"state":row.try_get::<String,_>("status")?,"context_note":row.try_get::<Option<String>,_>("note")?.as_deref().map(serde_json::from_str::<Value>).transpose()?});
    evidence::snapshot(conn, exec, &id, &mut context).await?;
    crate::context::compact_exec::restore_work(conn, exec, &id, &mut context).await?;
    Ok(context)
}
/// The message a Work began with, as the person wrote it, for a run that does not show it: neither its own message
/// nor in its history (upstream `WorkSession._original_request`). A worker's is that of the Work at the root. None
/// for a Work no message began, and for a message withdrawn since.
pub async fn original_request(conn: &mut SqliteConnection, exec: &str) -> Result<Option<Value>> {
    let first: Option<(i64, String)> = sqlx::query_as(
        "SELECT e.id,e.envelope FROM work_runs r JOIN work_nodes w ON w.id=r.work JOIN work_nodes root ON root.id=w.root
         JOIN executions x ON x.id=r.execution JOIN executions o ON o.id=root.owner_execution
         JOIN events e ON e.id=o.source AND e.entry_id=root.entry
         WHERE r.execution=?1 AND w.entry=root.entry AND x.source IS NOT e.id
          AND NOT EXISTS(SELECT 1 FROM main_inputs WHERE execution=?1 AND event=e.id)
          AND NOT EXISTS(SELECT 1 FROM compact_view_items v JOIN history_items h ON h.id=v.item
           WHERE v.execution=?1 AND v.message IS NOT NULL AND h.source_event=e.id)
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)",
    )
    .bind(exec)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((event, envelope)) = first else {
        return Ok(None);
    };
    // Withdrawing the message later reaches this run too.
    sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
        .bind(exec)
        .bind(event)
        .execute(&mut *conn)
        .await?;
    let text = crate::context::event::shown_text(conn, event, &envelope).await?;
    Ok(Some(json!({"event_id":event,"text":text})))
}
/// The unread mail of the turn's Work, and what `private_sent` marks once a request carries it.
pub async fn private_input(
    conn: &mut SqliteConnection,
    exec: &str,
) -> Result<(Vec<Value>, Option<i64>)> {
    match bound(conn, exec).await? {
        Some(work) => mailbox::unread(conn, &work, exec).await,
        None => Ok((Vec::new(), None)),
    }
}
pub(crate) use mailbox::sent as private_sent;
/// Mail that asks for another request. A command's exit, a child's report on its progress and its pause do
/// not: they are read with the next one. Nor does the end of a child that was stopped rather than returned
/// (#924): of a record, one closed under the stopping call's own key; of another Work, one its own run did not
/// decide. With `ends` unset no child's end asks for one: only what somebody told or asked the Work does (oracle
/// `_business_input_clause`, which counts an end where the Work would complete).
pub async fn has_mail(conn: &mut SqliteConnection, exec: &str, ends: bool) -> Result<bool> {
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_runs r JOIN work_mail m ON m.work=r.work WHERE r.execution=?1 AND m.body IS NOT NULL AND m.kind NOT IN('sandbox_completion','child_suspended') AND (?2 OR m.kind!='child_terminal') AND m.id>coalesce((SELECT watermark FROM work_consumption WHERE work=r.work),0)
        AND NOT(m.kind='message' AND EXISTS(SELECT 1 FROM work_runs c JOIN work_nodes n ON n.id=c.work
            WHERE c.execution=m.origin_execution AND n.parent=m.work))
        AND NOT(m.kind='child_terminal' AND CASE WHEN EXISTS(SELECT 1 FROM work_result_boundaries b WHERE b.mail=m.id)
            THEN substr(m.source_key,1,length(m.origin_execution)+1)=m.origin_execution||':'
            ELSE NOT EXISTS(SELECT 1 FROM work_runs c JOIN work_nodes n ON n.id=c.work
                WHERE c.execution=m.origin_execution AND n.parent=m.work) END))").bind(exec).bind(ends).fetch_one(conn).await?)
}
/// A command launched in `work` ended. A completion that waited for it commits as accepted; a Work that
/// goes on gets the one notice of its kind, unless it read the exit itself.
pub(crate) async fn command_ended(
    conn: &mut SqliteConnection,
    work: &str,
    exec: &str,
    notice: Option<(&str, &str)>,
) -> Result<()> {
    delegation::release(conn, work).await?;
    let live: bool = sqlx::query_scalar("SELECT status IN('active','need_input','queued') AND goal IS NOT NULL FROM work_nodes WHERE id=?")
        .bind(work)
        .fetch_one(&mut *conn)
        .await?;
    // What came of the command is stored whether or not its notice can be put.
    if let Some((key, notice)) = notice.filter(|_| live)
        && mailbox::put(conn, work, exec, key, "sandbox_completion", notice, None)
            .await
            .is_err()
    {
        eprintln!("the notice of a command could not be put into its Work");
    }
    Ok(())
}
/// The accepted finish of `work` commits if nothing holds it any more.
pub(crate) async fn released(conn: &mut SqliteConnection, work: &str) -> Result<()> {
    delegation::release(conn, work).await
}
/// The Works whose turn is over and whose accepted finish nothing holds any more: what held it went away
/// without a word that would have released it.
pub(crate) async fn releasable(conn: &mut SqliteConnection) -> Result<Vec<String>> {
    delegation::releasable(conn).await
}
/// A command that was lost runs or ended after all: the unread notices of its loss are not true any more.
pub(crate) async fn command_found(conn: &mut SqliteConnection, launch: &str) -> Result<()> {
    sqlx::query("UPDATE work_mail SET body=NULL WHERE body IS NOT NULL AND work=(SELECT work FROM terminal_work_calls WHERE handle=?1)
        AND origin_execution=(SELECT execution FROM host_calls WHERE handle=?1) AND substr(source_key,1,length(?1)+6)='lost:'||?1||':'
        AND id>coalesce((SELECT watermark FROM work_consumption c WHERE c.work=work_mail.work),0)")
        .bind(launch)
        .execute(conn)
        .await?;
    Ok(())
}
/// The Work read a command's exit before the notice of it: the unread notice says nothing new.
pub(crate) async fn command_read(
    conn: &mut SqliteConnection,
    work: &str,
    exec: &str,
    launch: &str,
) -> Result<()> {
    sqlx::query("UPDATE work_mail SET body=NULL WHERE work=?1 AND origin_execution=?2 AND source_key=?3 AND id>coalesce((SELECT watermark FROM work_consumption WHERE work=?1),0)")
        .bind(work)
        .bind(exec)
        .bind(format!("completion:{launch}"))
        .execute(conn)
        .await?;
    Ok(())
}
/// The run's Work is paused, if pausing it is the last decision of the request's calls: the run is over, and
/// a resume starts the next one. What the same calls had decided before is withdrawn.
pub async fn pause(conn: &mut SqliteConnection, exec: &str, logical: &str) -> Result<bool> {
    let Some(id) = bound(conn, exec).await? else {
        return Ok(false);
    };
    let accepted: Option<String> = sqlx::query_scalar(
        "WITH RECURSIVE calls(op,n) AS(SELECT operation_id,ordinal FROM model_tool_intents WHERE execution=?1 AND logical=?2
            UNION SELECT o.operation_id,c.n FROM calls c JOIN operations o ON o.namespace=?1 AND o.parent=c.op)
         SELECT o.operation_id FROM calls c JOIN operations o ON o.namespace=?1 AND o.operation_id=c.op
         WHERE o.target='manage_task' AND o.state='confirmed'
         AND json_extract(o.result,'$.proposal')='suspended' AND json_extract(o.result,'$.settlement')='after_original_batch'
         AND NOT EXISTS(SELECT 1 FROM calls later WHERE later.n>c.n
            AND (later.op IN(SELECT operation FROM work_proposals WHERE execution=?1)
              OR later.op IN(SELECT operation FROM work_waits WHERE execution=?1 AND state='proposed')))
         ORDER BY c.n DESC LIMIT 1",
    )
    .bind(exec)
    .bind(logical)
    .fetch_optional(&mut *conn)
    .await?;
    let Some(op) = accepted else {
        return Ok(false);
    };
    sqlx::query("DELETE FROM work_proposals WHERE execution=? AND logical=?")
        .bind(exec)
        .bind(logical)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE work_waits SET state='cancelled' WHERE execution=? AND logical=? AND state='proposed'")
        .bind(exec)
        .bind(logical)
        .execute(&mut *conn)
        .await?;
    // Settled once: the run may be taken up again after the pause.
    sqlx::query("UPDATE operations SET result=json_set(result,'$.settlement','settled') WHERE namespace=? AND operation_id=?")
        .bind(exec)
        .bind(&op)
        .execute(&mut *conn)
        .await?;
    let parent: Option<String> = sqlx::query_scalar("SELECT parent FROM work_nodes WHERE id=?")
        .bind(&id)
        .fetch_one(&mut *conn)
        .await?;
    if let Some(parent) = parent {
        let told = json!({"child_id":id,"state":"suspended"}).to_string();
        mailbox::put(conn, &parent, exec, &op, "child_suspended", &told, None).await?;
    }
    sqlx::query("UPDATE main_turns SET result=? WHERE execution=?")
        .bind(json!({"suspended":id}).to_string())
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    control::suspend(conn, &id).await?;
    Ok(true)
}
pub async fn settle(
    conn: &mut SqliteConnection,
    exec: &str,
    logical: &str,
    final_result: Option<&Value>,
) -> Result<bool> {
    let Some(id) = bound(conn, exec).await? else {
        return Ok(false);
    };
    let proposal=sqlx::query("SELECT operation,summary,kind FROM work_proposals WHERE execution=? AND logical=? ORDER BY rowid DESC LIMIT 1").bind(exec).bind(logical).fetch_optional(&mut *conn).await?;
    let (op, summary, kind) = if let Some(row) = proposal {
        (
            row.try_get("operation")?,
            row.try_get::<Option<String>, _>("summary")?
                .unwrap_or_default(),
            row.try_get::<String, _>("kind")?,
        )
    } else if let Some(result) = final_result {
        (
            logical.to_owned(),
            result
                .as_str()
                .or(result["content"].as_str())
                .map(str::to_owned)
                .unwrap_or_else(|| {
                    if result["role"] == "assistant" && result["content"].is_null() {
                        String::new()
                    } else {
                        result.to_string()
                    }
                }),
            "completed".into(),
        )
    } else {
        return Ok(false);
    };
    if !(kind == "completed" && delegation::defer(conn, &id, exec, &op, &summary).await?) {
        tree::terminal(conn, &id, exec, &op, &kind, &summary).await?;
        // The turn that held the finishes above is over, whatever became of the Work.
        if kind == "need_input" || !delegation::returned(conn, &id, &format!("{exec}:{op}")).await?
        {
            delegation::release_above(conn, &id).await?;
        }
    }
    if kind == "need_input"
        && !sqlx::query_scalar::<_, bool>("SELECT parent IS NOT NULL FROM work_nodes WHERE id=?")
            .bind(&id)
            .fetch_one(&mut *conn)
            .await?
    {
        questions::register(conn, &id, exec).await?;
    }
    sqlx::query("UPDATE main_turns SET result=? WHERE execution=?")
        .bind(json!(summary).to_string())
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
        .bind(exec)
        .execute(conn)
        .await?;
    Ok(true)
}
