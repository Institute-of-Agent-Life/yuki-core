//! A delegation record: a Work a native coding agent runs on the owner's connected computer, never
//! a Main. The core keeps its facts, its controls and its timeline; the connector plugin drives the
//! native session.
//!
//! A control is bound to its record, the turn it was issued for, the Client input it carries (if
//! any) and the plugin revision that may carry it. It goes out once: the Host's dispatch check runs
//! in the transaction that hands it to the plugin's pipe, pending → writing. The plugin's answer
//! makes it sent, or refused when it never reached the device; no answer leaves its outcome unknown,
//! and the device journal is read by its key (EXT-012's get), under the same admission, until a
//! status settles it there. An unknown control is never failed, never sent again, and never holds
//! back the record's later ones.
//!
//! What a control did is read from one table, `rule`, keyed by its intent and what a receipt says
//! of it, whichever way the receipt came. A decision that depends on a control reaching the device
//! (a resume's new parent, a fork) waits for its row, or is undone exactly when the row is a refusal.
//!
//! A native event moves the record only when it names the record's current turn; any other event
//! only enters the timeline. A record holds its native session until the device stops it or lets it
//! go, and a Work completes only when nothing under it, at any depth, still holds one.
use super::{
    mailbox,
    tree::{self, Scope},
};
use crate::{
    Result,
    runtime::main::Config,
    store::{Mutation, Store},
};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Row, SqliteConnection, sqlite::SqliteRow};
use std::collections::HashSet;
use std::sync::{LazyLock, Mutex};

/// start_subtask's delegation fields, as the model wrote them.
#[derive(Clone, Debug, Default)]
pub struct Spec {
    pub agent: Option<String>,
    pub device: Option<String>,
    pub session: Option<String>,
    pub cwd: Option<String>,
    pub relationship: Option<String>,
    pub scope: Option<Value>,
    pub notify_turn_end: Option<bool>,
    pub fork: bool,
}

/// A refusal the model reads as {ok:false,error,message,...detail}.
#[derive(Debug)]
pub struct Refused {
    error: &'static str,
    message: String,
    detail: Value,
}
impl Refused {
    pub fn new(error: &'static str, message: impl Into<String>) -> Self {
        Self {
            error,
            message: message.into(),
            detail: json!({}),
        }
    }
    fn with(mut self, key: &str, value: Value) -> Self {
        self.detail[key] = value;
        self
    }
    pub fn result(&self) -> Value {
        let mut out = self.detail.clone();
        out["error"] = json!(self.error);
        out["message"] = json!(self.message);
        out
    }
}
impl std::fmt::Display for Refused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.error)
    }
}
impl std::error::Error for Refused {}

/// A step of a control's write-out, each in its own writer transaction.
pub enum Change {
    /// Hand a pending control to the plugin's pipe: the Host's dispatch check runs, and it is
    /// writing when its bytes leave. With no running `generation` it is refused only when its plugin
    /// can no longer carry it. With `read`, hand the pipe a journal read of an unknown control
    /// instead, under the same admission; one not admitted is made again later.
    Claim {
        key: String,
        generation: Option<String>,
        read: bool,
    },
    /// The plugin took a writing control.
    Sent(String),
    /// The plugin refused a writing control: it never reached the device.
    Refused(String, Value),
    /// A writing control got no answer: its outcome is unknown until the journal says.
    Lost(String),
    /// What the device journal said of an unknown control, if it answered.
    Read { key: String, reply: Option<Value> },
}

fn full_access() -> Value {
    json!({"write_paths":["/"],"network":true,"commands":["*"]})
}
const CLOSED: [&str; 3] = ["completed", "failed", "cancelled"];
/// Delegation states in which the record no longer holds its native session.
const LET_GO: [&str; 4] = ["completed", "failed", "cancelled", "released"];
/// A control that opens a turn of the record's session.
fn opens(intent: &str) -> bool {
    matches!(intent, "prompt" | "watch")
}
/// A control that stops what the record runs, or lets its session go.
fn cleanup(intent: &str) -> bool {
    matches!(intent, "cancel" | "detach")
}

/// What a receipt says of a control, however it reached the core: the device's control_receipt,
/// the receipt the connector's journal folded under the control's key (fold_receipt, read by get),
/// the plugin's refusal of the write, or a native event that resolves a request.
#[derive(Clone, Copy, PartialEq, Debug)]
enum Said {
    /// Nothing certain: the journal does not know the key, or the device still calls it unknown.
    Unknown,
    /// The write was refused: it never reached the device.
    Refused,
    /// The device refused it.
    Rejected,
    /// The device holds no such operation.
    Missing,
    /// The device took it: admitted, accepted, delivered, queued or running.
    Took,
    /// The native run it belongs to ended: completed, failed or cancelled.
    Ended(&'static str),
    /// The device submitted the answer.
    Answered,
    /// The request was already resolved natively.
    Resolved,
    /// The device detached the record from its session.
    Detached,
}
// After revocation, keep only the finite state transition. Neither plugin
// errors nor arbitrary native status strings are safe to relay to the parent.
fn lifecycle(said: Said) -> &'static str {
    match said {
        Said::Unknown => "unknown",
        Said::Refused => "refused",
        Said::Rejected => "rejected",
        Said::Missing => "original_operation_not_found",
        Said::Took => "accepted",
        Said::Ended(outcome) => outcome,
        Said::Answered => "response_submitted",
        Said::Resolved => "request_resolved",
        Said::Detached => "detached",
    }
}
fn error_code(receipt: &Value) -> Option<&str> {
    receipt["error"]["code"]
        .as_str()
        .or(receipt["error"].as_str())
}
fn said(r: &Value) -> Said {
    let error = error_code(r);
    let word = match (error, r["outcome"].as_str(), r["status"].as_str()) {
        (Some(code @ ("request_resolved" | "original_operation_not_found")), ..) => code,
        (_, Some(outcome), _) => outcome,
        // The journal's fold: a key it does not know, or a status the device itself still calls
        // unknown, says nothing yet; an error the device never admitted is its refusal.
        (_, None, Some("unknown" | "not_found")) => "unknown",
        (Some(_), None, _) if r["admitted"] != true => "rejected",
        _ if r["response_submitted"] == true => "response_submitted",
        _ if r["detached"] == true => "detached",
        (_, None, Some(status)) => status,
        _ if r["admitted"] == true => "admitted",
        _ => "unknown",
    };
    match word {
        "request_resolved" => Said::Resolved,
        "original_operation_not_found" => Said::Missing,
        "refused" => Said::Refused,
        "rejected" => Said::Rejected,
        "admitted" | "accepted" | "delivered" | "queued" | "running" | "idle" => Said::Took,
        "completed" | "succeeded" => Said::Ended("completed"),
        "failed" => Said::Ended("failed"),
        "cancelled" => Said::Ended("cancelled"),
        "response_submitted" => Said::Answered,
        "detached" => Said::Detached,
        _ => Said::Unknown,
    }
}

/// One row of the receipt table.
#[derive(Clone, Copy, PartialEq, Debug)]
struct Rule {
    /// What the control becomes. unknown: nothing changes, and its journal is read again later;
    /// sent: the device has it, and a later receipt under its key may still advance it; settled: it
    /// took effect; refused: it definitely had none, and the Work that issued it hears so. Settled
    /// and refused are final.
    state: &'static str,
    /// What it does to the record.
    effect: Effect,
}
#[derive(Clone, Copy, PartialEq, Debug)]
enum Effect {
    None,
    /// The turn the control opened runs, on the session the receipt names.
    Running,
    /// The turn the control opened ended natively.
    Ended(&'static str),
    /// The control that opened the turn never ran: a resume it carried is undone; any other turn
    /// fails, holding no session.
    NeverRan,
    /// The device stopped the run or let the session go: the record no longer holds it.
    LetGo(&'static str),
    /// The request the answer was for is now in this state.
    Request(&'static str),
}
/// The receipt table: what a control of `intent` becomes, and does, once a receipt says `said` of
/// it. Live receipts, journal reads, the plugin's refusals and native resolutions of a request are
/// read here and nowhere else.
fn rule(intent: &str, said: Said) -> Rule {
    use {Effect as E, Said as S};
    let (state, effect) = match (intent, said) {
        (_, S::Unknown) => ("unknown", E::None),
        // A turn's opening control has done its part once the device admits it: the turn's end comes
        // as its own event.
        ("prompt" | "watch", S::Took) => ("settled", E::Running),
        ("prompt" | "watch", S::Ended(how)) => ("settled", E::Ended(how)),
        ("prompt" | "watch", S::Refused | S::Rejected | S::Missing) => ("refused", E::NeverRan),
        // An answer, a cancel or a detach the device only took has not acted yet.
        ("respond" | "cancel" | "detach", S::Took) => ("sent", E::None),
        ("respond", S::Answered) => ("settled", E::Request("answered")),
        ("respond", S::Resolved | S::Ended(_)) => ("settled", E::Request("resolved")),
        ("respond", S::Refused | S::Rejected | S::Missing) => ("refused", E::Request("open")),
        ("cancel", S::Ended(_) | S::Detached) => ("settled", E::LetGo("cancelled")),
        // The pinned producer ends only the relationship of an operation it does not hold: nothing
        // native is left to let go.
        ("detach", S::Detached | S::Missing | S::Ended(_)) => ("settled", E::LetGo("released")),
        (_, S::Refused | S::Rejected | S::Missing) => ("refused", E::None),
        ("queue" | "steer", _) => ("settled", E::None),
        // A word the intent does not expect shows only that the device has the control.
        _ => ("sent", E::None),
    };
    Rule { state, effect }
}

pub async fn is_record(conn: &mut SqliteConnection, id: &str) -> Result<bool> {
    Ok(
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_delegations WHERE work=?)")
            .bind(id)
            .fetch_one(conn)
            .await?,
    )
}
/// What blocks the Operator from resuming a record: its session until the device lets it go, then
/// that only a Work resumes a record. None for any other Work.
pub(crate) async fn resume_blocker(
    conn: &mut SqliteConnection,
    id: &str,
) -> Result<Option<&'static str>> {
    let state: Option<String> =
        sqlx::query_scalar("SELECT state FROM work_delegations WHERE work=?")
            .bind(id)
            .fetch_optional(conn)
            .await?;
    Ok(state.map(|s| {
        if LET_GO.contains(&s.as_str()) {
            "precondition_failed"
        } else {
            "session_release_pending"
        }
    }))
}

struct Record {
    relationship: String,
    status: String,
    state: String,
    parent: Option<String>,
}
/// Not the caller's record: who asks learns nothing else of it.
pub(super) fn foreign(error: crate::Error) -> crate::Error {
    if error.to_string() == tree::DENIED {
        Refused::new("subtask_not_owned", "id 不是当前任务的子任务。").into()
    } else {
        error
    }
}
async fn record(conn: &mut SqliteConnection, s: &Scope, id: &str) -> Result<Record> {
    tree::authorize(conn, s, id).await.map_err(foreign)?;
    let row = sqlx::query("SELECT d.relationship,d.state,w.status,w.parent FROM work_delegations d JOIN work_nodes w ON w.id=d.work WHERE d.work=?")
        .bind(id)
        .fetch_one(conn)
        .await?;
    Ok(Record {
        relationship: row.try_get("relationship")?,
        status: row.try_get("status")?,
        state: row.try_get("state")?,
        parent: row.try_get("parent")?,
    })
}

/// The agent_control tool `exec`'s tools were frozen with, if any.
async fn frozen_control(
    conn: &mut SqliteConnection,
    exec: &str,
) -> Result<Option<crate::tools::registry::Tool>> {
    let body: Option<String> = sqlx::query_scalar("SELECT m.body FROM tool_manifests m JOIN execution_tool_views v USING(revision) WHERE v.execution=?")
        .bind(exec)
        .fetch_optional(&mut *conn)
        .await?;
    Ok(body
        .as_deref()
        .map(crate::tools::registry::frozen)
        .transpose()?
        .and_then(|m| m.get(crate::tools::contract::AGENT_CONTROL).cloned()))
}
/// The plugin and revision that write controls out for `exec`: the agent_control provider its tools
/// were frozen with.
async fn provider(conn: &mut SqliteConnection, exec: &str) -> Result<Option<(String, String)>> {
    Ok(frozen_control(conn, exec)
        .await?
        .and_then(|t| t.provider)
        .map(|p| (p.id, p.revision)))
}
fn unavailable() -> Refused {
    Refused::new(
        "agent_control_unavailable",
        "没有可写出编码 Agent 控制的插件",
    )
}

/// Queue a control for `work` under `key`, bound to the turn it is for and, for a Client input, the
/// event that carries it. A cancel or detach goes under the revision the record's current run was
/// started with, whoever stops it; any other control under the revision `exec`'s tools were frozen
/// with, which must be the record's own plugin.
#[allow(clippy::too_many_arguments)]
async fn control(
    conn: &mut SqliteConnection,
    work: &str,
    issuer: Option<&str>,
    exec: &str,
    key: &str,
    intent: &str,
    body: Value,
    event: Option<i64>,
) -> Result<String> {
    let (plugin, turn, started): (String, Option<String>, Option<String>) = sqlx::query_as(
        "SELECT d.plugin,d.turn,c.revision FROM work_delegations d LEFT JOIN work_native_controls c ON c.key=d.turn WHERE d.work=?",
    )
    .bind(work)
    .fetch_one(&mut *conn)
    .await?;
    // Deny an outstanding shared permission on its original turn even
    // when the provider has gone away. Admission still checks that exact
    // revision and authorisation before any control reaches a device.
    let revision = if cleanup(intent)
        || (issuer.is_none() && intent == "respond" && body["answer"] == "deny")
    {
        started.ok_or_else(unavailable)?
    } else {
        match provider(conn, exec).await? {
            Some((id, revision)) if id == plugin => revision,
            _ => return Err(unavailable().into()),
        }
    };
    let turn = if opens(intent) {
        key.to_owned()
    } else {
        turn.ok_or_else(unavailable)?
    };
    sqlx::query("INSERT INTO work_native_controls(key,work,issuer,execution,event,turn,revision,intent,body,state,created)
        VALUES(?,?,?,?,?,?,?,?,?,'pending',?) ON CONFLICT(key) DO NOTHING")
        .bind(key)
        .bind(work)
        .bind(issuer)
        .bind(exec)
        .bind(event)
        .bind(&turn)
        .bind(revision)
        .bind(intent)
        .bind(body.to_string())
        .bind(tree::tick()?)
        .execute(conn)
        .await?;
    Ok(key.to_owned())
}

/// The requests of a record's current turn, and which of them wait for an answer its parent may give.
pub(crate) const ASKED: &str =
    "work_delegation_requests r JOIN work_delegations d ON d.work=r.work AND d.turn=r.turn";
pub(crate) const UNANSWERED: &str = "d.relationship!='observe' AND r.answer_at IN('yuki_or_user','deny_only') AND r.answer_state='open'";
/// The open requests of a record's current turn that its parent may answer, oldest first.
pub async fn unanswered(conn: &mut SqliteConnection, work: &str) -> Result<Vec<Value>> {
    let rows = sqlx::query(&format!("SELECT r.permission,r.kind,r.tool,r.received,r.answer_at FROM {ASKED} WHERE r.work=? AND {UNANSWERED} ORDER BY r.received,r.permission"))
        .bind(work)
        .fetch_all(conn)
        .await?;
    rows.iter()
        .map(|r| {
            Ok(json!({"permission_id":r.try_get::<String,_>("permission")?,"kind":r.try_get::<String,_>("kind")?,
                "tool":r.try_get::<Option<String>,_>("tool")?,"received_ms":r.try_get::<i64,_>("received")?,
                "answer_at":r.try_get::<String,_>("answer_at")?}))
        })
        .collect()
}
/// #659: a Work never sleeps on a delegation it owns that is waiting for that Work's answer. The
/// caller has proven the ownership: nobody else learns of the requests.
pub async fn refuse_wait(conn: &mut SqliteConnection, work: &str) -> Result<()> {
    let open = unanswered(conn, work).await?;
    if open.is_empty() {
        return Ok(());
    }
    let listed = open
        .iter()
        .map(|r| {
            format!(
                "permission_id={} kind={} tool={} received_ms={}",
                r["permission_id"].as_str().unwrap_or_default(),
                r["kind"].as_str().unwrap_or_default(),
                r["tool"].as_str().unwrap_or("-"),
                r["received_ms"]
            )
        })
        .collect::<Vec<_>>()
        .join("; ");
    Err(Refused::new(
        "run_waiting_for_you",
        format!("委派 {work} 正在等你回答：{listed}。先用 message_task 回答，再等待。"),
    )
    .with("work_id", json!(work))
    .with("requests", json!(open))
    .into())
}

/// start_subtask with an executor: register the record and its first control, and return. The
/// connector is written to after this commits (#637).
#[allow(clippy::too_many_arguments)]
pub async fn start(
    conn: &mut SqliteConnection,
    cfg: &Config,
    s: &Scope,
    exec: &str,
    op: &str,
    goal: &str,
    brief: &Value,
    spec: &Spec,
) -> Result<Value> {
    let relationship = spec.relationship.as_deref().unwrap_or("delegate");
    let Some(agent) = spec.agent.as_deref() else {
        // A session is a native ID only once the agent is fixed; alone it names a record.
        if let Some(session) = spec.session.as_deref() {
            if is_record(conn, session).await? {
                return resume(conn, s, exec, op, session, Some(goal)).await;
            }
            return Err(Refused::new(
                "unknown_session",
                "没有这个委派记录；要接上原生会话，请同时给出 executor.agent",
            )
            .into());
        }
        return Err(Refused::new("executor_required", "委派须给出 executor.agent").into());
    };
    let observe = relationship == "observe";
    if observe && spec.scope.is_some() {
        return Err(Refused::new("invalid_scope", "观察关系只看不做，没有权限范围").into());
    }
    if (relationship != "delegate" || spec.fork) && spec.session.is_none() {
        return Err(Refused::new("session_required", "观察、接管或分叉须指定原生会话").into());
    }
    if spec.fork && relationship != "delegate" {
        return Err(Refused::new("invalid_fork", "只有委派可以从原生会话分叉").into());
    }
    let (plugin, _) = provider(conn, exec).await?.ok_or_else(unavailable)?;
    let device = match spec.device.clone() {
        Some(device) => device,
        None => {
            let open: Vec<String> = sqlx::query_scalar("SELECT DISTINCT device FROM connector_connections WHERE plugin=? AND NOT closed AND expires>?")
                .bind(&plugin)
                .bind(tree::tick()? / 1000)
                .fetch_all(&mut *conn)
                .await?;
            match open.as_slice() {
                [one] => one.clone(),
                _ => return Err(Refused::new("device_required", "请指定 executor.device").into()),
            }
        }
    };
    let grant = if matches!(
        crate::host::devices::owner(conn, exec, &json!({"device_id":device})).await?,
        crate::host::devices::Devices::Owned(_)
    ) {
        None
    } else {
        // A recipient may only start a fresh delegation on the exact shared instance.
        // Native session selection, observation, takeover and cwd stay owner-only.
        if relationship != "delegate" || spec.session.is_some() || spec.fork || spec.cwd.is_some() {
            return Err(Refused::new("device_not_authorized", "共享实例只允许新委派").into());
        }
        Some(
            shared_grant(conn, exec, &device, agent, None, false)
                .await?
                .ok_or_else(|| {
                    Refused::new("device_not_authorized", "这台电脑不属于本轮的请求者")
                })?,
        )
    };
    if !crate::host::personal::connector::live(conn, &plugin, &device).await? {
        return Err(Refused::new("device_unavailable", "这台电脑现在没有在线连接").into());
    }
    // A fork creates a session of its own: the one it forks from is neither owned nor touched.
    let (session, fork_from) = if spec.fork {
        (None, spec.session.clone())
    } else {
        (spec.session.clone(), None)
    };
    if !observe && let Some(session) = session.as_deref() {
        conflict(conn, &device, agent, session, None).await?;
    }
    let parent = if observe {
        None
    } else {
        Some(
            s.work
                .as_deref()
                .ok_or_else(|| Refused::new("task_required", "委派须在当前任务下发起"))?,
        )
    };
    let goal = goal.trim();
    if goal.is_empty() {
        return Err(Refused::new("goal_required", "委派须给出目标").into());
    }
    let id = tree::create(conn, cfg, exec, s, goal, parent, false).await?;
    let scope = (!observe).then(|| spec.scope.clone().unwrap_or_else(full_access));
    // An observation tells its conversation of turn ends only when asked; a delegation always reports to its parent.
    let notify = !observe || spec.notify_turn_end == Some(true);
    sqlx::query(
        "INSERT INTO work_delegations VALUES(?,?,?,?,?,?,?,?,?,?,NULL,NULL,'dispatching',NULL,?)",
    )
    .bind(&id)
    .bind(&plugin)
    .bind(&device)
    .bind(agent)
    .bind(&session)
    .bind(&fork_from)
    .bind(&spec.cwd)
    .bind(relationship)
    .bind(scope.as_ref().map(Value::to_string))
    .bind(notify)
    .bind(tree::tick()?)
    .execute(&mut *conn)
    .await?;
    if let Some(grant) = grant {
        sqlx::query("INSERT INTO agent_share_runs(work,grant_id) VALUES(?,?)")
            .bind(&id)
            .bind(grant)
            .execute(&mut *conn)
            .await?;
    }
    let mut text = goal.to_owned();
    for (label, key) in [
        ("背景", "context"),
        ("验收", "acceptance"),
        ("文件", "files"),
    ] {
        if let Some(v) = brief.get(key).filter(|v| !v.is_null()) {
            text.push_str(&format!(
                "\n\n{label}：{}",
                v.as_str().map_or_else(|| v.to_string(), str::to_owned)
            ));
        }
    }
    let intent = if observe { "watch" } else { "prompt" };
    let key = control(
        conn,
        &id,
        s.work.as_deref(),
        exec,
        &format!("{exec}:{op}"),
        intent,
        json!({"text":text}),
        None,
    )
    .await?;
    open_turn(conn, &id, &key).await?;
    Ok(
        json!({"child_id":id,"work_id":id,"parent_work_id":parent,"status":"dispatching","relationship":relationship,
        "scope":scope,"executor":{"agent":agent,"device":device},"session":session,"fork_from":fork_from,"control":key}),
    )
}
/// Refuse a second live owner of one native session (#639).
async fn conflict(
    conn: &mut SqliteConnection,
    device: &str,
    agent: &str,
    session: &str,
    except: Option<&str>,
) -> Result<()> {
    let owner: Option<String> = sqlx::query_scalar("SELECT work FROM work_delegations WHERE device=? AND agent=? AND session=? AND work IS NOT ?
        AND relationship!='observe' AND state NOT IN('completed','failed','cancelled','released')")
        .bind(device).bind(agent).bind(session).bind(except).fetch_optional(&mut *conn).await?;
    match owner {
        Some(owner) => Err(Refused::new(
            "conflict",
            format!("该会话已由委派 {owner} 拥有（原生会话同时只有一个回合）"),
        )
        .with("owner", json!(owner))
        .into()),
        None => Ok(()),
    }
}
/// The control `key` opened the record's current turn: its events, and only they, move the record.
async fn open_turn(conn: &mut SqliteConnection, id: &str, key: &str) -> Result<()> {
    sqlx::query("UPDATE work_delegations SET turn=?,ended=NULL WHERE work=?")
        .bind(key)
        .bind(id)
        .execute(conn)
        .await?;
    Ok(())
}

/// message_task to a record: an answer to one of its current turn's requests, or text queued or
/// steered into its session. An observation only watches.
#[allow(clippy::too_many_arguments)]
pub async fn message(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    op: &str,
    id: &str,
    text: &str,
    reply_to: Option<&str>,
    answer: Option<&Value>,
    mode: Option<&str>,
) -> Result<Value> {
    let r = record(conn, s, id).await?;
    if share_ended(conn, id).await? {
        return Err(Refused::new("device_not_authorized", "该实例的共享已结束").into());
    }
    if r.relationship == "observe" {
        return Err(observe_only().into());
    }
    if CLOSED.contains(&r.status.as_str()) {
        return Err(Refused::new(
            "work_closed",
            "这个委派已结束；要继续请用 manage_task(resume)",
        )
        .into());
    }
    let key = format!("{exec}:{op}");
    let text = Some(text).filter(|t| !t.trim().is_empty());
    let Some(answer) = answer else {
        let text = text.ok_or_else(|| Refused::new("text_required", "message_task 须给出 text"))?;
        let intent = mode.unwrap_or("queue");
        let key = control(
            conn,
            id,
            s.work.as_deref(),
            exec,
            &key,
            intent,
            json!({"text":text}),
            None,
        )
        .await?;
        return Ok(json!({"work_id":id,"control":key,"status":"queued","mode":intent}));
    };
    let permission =
        reply_to.ok_or_else(|| Refused::new("reply_to_required", "回答须用 reply_to 指明请求"))?;
    let row = sqlx::query("SELECT r.answer_at,r.answer_state FROM work_delegation_requests r JOIN work_delegations d ON d.work=r.work AND d.turn=r.turn
        WHERE r.work=? AND r.permission=?")
        .bind(id)
        .bind(permission)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| Refused::new("unknown_request", "这个委派当前回合没有这条请求"))?;
    let answer_at: String = row.try_get("answer_at")?;
    if row.try_get::<String, _>("answer_state")? != "open" {
        return Err(Refused::new("request_already_answered", "这条请求已经回答过").into());
    }
    if answer_at == "native_terminal" {
        return Err(
            Refused::new("answer_in_native_terminal", "这条请求只能在原生终端里回答").into(),
        );
    }
    if answer_at == "deny_only" && *answer != "deny" {
        return Err(Refused::new("deny_only", "这条请求只能拒绝").into());
    }
    sqlx::query("UPDATE work_delegation_requests SET answer_state='answering' WHERE work=?1 AND permission=?2
        AND turn=(SELECT turn FROM work_delegations WHERE work=?1)")
        .bind(id)
        .bind(permission)
        .execute(&mut *conn)
        .await?;
    sync_questions(conn, id).await?;
    let key = control(
        conn,
        id,
        s.work.as_deref(),
        exec,
        &key,
        "respond",
        json!({"permission_id":permission,"answer":answer,"text":text}),
        None,
    )
    .await?;
    let remaining = unanswered(conn, id).await?;
    Ok(json!({"work_id":id,"control":key,"status":"queued","remaining":remaining}))
}
/// Provider approval is narrower than Work ownership. Only the currently
/// open resource prompt of this provider's exact grant can cross this boundary.
pub(crate) async fn provider_answer(
    conn: &mut SqliteConnection,
    owner: &str,
    permission: i64,
    operation: &str,
    answer: &Value,
) -> Result<Value> {
    let (id,manager,native): (String,String,String) = sqlx::query_as(
        "SELECT d.work,w.owner_execution,r.permission FROM client_native_permissions r
         JOIN work_delegations d ON d.work=r.work AND d.turn=r.turn
         JOIN work_nodes w ON w.id=d.work JOIN agent_share_runs a ON a.work=d.work
         JOIN agent_share_status g ON g.id=a.grant_id
         WHERE r.id=? AND g.provider=? AND g.state='active' AND r.answer_state='open'
         AND r.answer_at='deny_only' AND d.state='waiting_parent'
         AND NOT EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event WHERE s.work=d.work)")
        .bind(permission).bind(owner).fetch_optional(&mut *conn).await?.ok_or("not_found")?;
    sqlx::query("UPDATE work_delegation_requests SET answer_state='answering' WHERE (work,turn,permission)=(SELECT work,turn,permission FROM agent_permission_ids WHERE id=?)")
        .bind(permission).execute(&mut *conn).await?;
    sync_questions(conn, &id).await?;
    let key = control(
        conn,
        &id,
        None,
        &manager,
        operation,
        "respond",
        json!({"permission_id":native,"answer":answer,"text":null}),
        None,
    )
    .await?;
    Ok(
        json!({"permission_id":permission.to_string(),"operation_id":key,"status":"queued","error":null}),
    )
}

async fn share_ended(conn: &mut SqliteConnection, id: &str) -> Result<bool> {
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM agent_share_runs a JOIN agent_share_status g ON g.id=a.grant_id
        WHERE a.work=? AND g.state<>'active')").bind(id).fetch_one(conn).await?)
}

/// Notify only a live parent of its own record. The inbox key is independent
/// of the HTTP request ID, so a second revoke cannot deliver a second notice.
pub(crate) async fn notify_share_ended(conn: &mut SqliteConnection, grant: &str) -> Result<usize> {
    let pairs: Vec<(String, String)> = sqlx::query_as(
        "SELECT w.id,w.parent FROM agent_share_runs a JOIN work_nodes w ON w.id=a.work
         JOIN work_nodes p ON p.id=w.parent
         WHERE a.grant_id=? AND w.status IN ('active','queued','need_input')
         AND p.status IN ('active','queued','need_input')
         AND NOT EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event
                        WHERE s.work IN (w.id,p.id)) ORDER BY w.id",
    )
    .bind(grant)
    .fetch_all(&mut *conn)
    .await?;
    let mut count = 0;
    for (id, parent) in pairs {
        let key = format!("share-ended:{grant}:{id}");
        let notified: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM work_mail WHERE work=? AND source_key=?)",
        )
        .bind(&parent)
        .bind(&key)
        .fetch_one(&mut *conn)
        .await?;
        if notified {
            continue;
        }
        let from = origin(conn, &id).await?;
        let card = json!({"kind":"external_agent_share_ended","grant_id":grant,"work_id":id,
            "detail":"机主已撤销共享。新的输入和提问已停止转交。已收到的成果仍可用，在途操作是否停止须以原生回执为准。"});
        mailbox::put(
            conn,
            &parent,
            &from,
            &key,
            "external_agent_share_ended",
            &card.to_string(),
            None,
        )
        .await?;
        // Keep only approvals whose denial is already on its way. A refusal
        // cannot reopen the grantee's question after the grant has ended.
        sqlx::query(
            "UPDATE work_delegation_requests SET answer_state='resolved'
            WHERE work=? AND answer_state='open' AND answer_at!='native_terminal'",
        )
        .bind(&id)
        .execute(&mut *conn)
        .await?;
        // An unread delegation question must not surface after its permission ends.
        sqlx::query("UPDATE work_mail SET body=NULL WHERE work=? AND kind='delegation_request'
            AND source_key GLOB ? AND id>coalesce((SELECT watermark FROM work_consumption WHERE work=?),0)")
            .bind(&parent).bind(format!("request:{id}:*")).bind(&parent).execute(&mut *conn).await?;
        sync_questions(conn, &id).await?;
        signal(conn, &parent, &id, &format!("request:{key}")).await?;
        ask_deferred(conn, &parent, &key).await?;
        recompute(conn, &id).await?;
        count += 1;
    }
    Ok(count)
}

fn observe_only() -> Refused {
    Refused::new(
        "observe_only",
        "观察关系只看不答：不发送输入，也不回答或拒绝请求。",
    )
}

/// The Client's input to a record: queued into its native session, never a Main; an observation
/// refuses it. The control carries `event`, so the input's erasure withdraws it. The control's key,
/// or None when `id` is no record.
pub async fn client_input(
    conn: &mut SqliteConnection,
    id: &str,
    manager: &str,
    key: &str,
    event: i64,
    text: &str,
) -> Result<Option<String>> {
    let row = sqlx::query("SELECT d.relationship,w.status FROM work_delegations d JOIN work_nodes w ON w.id=d.work WHERE d.work=?")
        .bind(id)
        .fetch_optional(&mut *conn)
        .await?;
    let Some(row) = row else {
        return Ok(None);
    };
    if share_ended(conn, id).await? {
        return Err("precondition_failed".into());
    }
    if row.try_get::<String, _>("relationship")? == "observe" {
        return Err("observe_only".into());
    }
    if CLOSED.contains(&row.try_get::<String, _>("status")?.as_str()) {
        return Err("precondition_failed".into());
    }
    let key = control(
        conn,
        id,
        None,
        manager,
        &format!("{manager}:{key}"),
        "queue",
        json!({"text":text}),
        Some(event),
    )
    .await?;
    Ok(Some(key))
}

/// manage_task(release) of a record.
pub async fn stop(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    op: &str,
    id: &str,
    status: &str,
    reason: &str,
) -> Result<Value> {
    let r = record(conn, s, id).await?;
    if r.status == "failed" && r.relationship != "observe" {
        return Err(Refused::new(
            "failed_record_release",
            "已失败的委派先用 cancel 放弃恢复；需要交还会话的话，之后再 release",
        )
        .into());
    }
    close(
        conn,
        s.work.as_deref(),
        exec,
        &format!("{exec}:{op}"),
        id,
        status,
        reason,
    )
    .await
}
/// Cancel, fail or release a record, on its own or under a Work being stopped. Its Work closes now
/// and a cancel, or a detach, goes to its device under the authority its current run was started
/// with; the native session keeps this record as its owner until the device stops it or lets it go.
/// An observation only stops watching. A record already closed keeps its state; it asks its device
/// again only while it holds its session and every cleanup it asked for was definitely refused.
pub(crate) async fn close(
    conn: &mut SqliteConnection,
    issuer: Option<&str>,
    exec: &str,
    key: &str,
    id: &str,
    status: &str,
    reason: &str,
) -> Result<Value> {
    let row = sqlx::query("SELECT d.relationship,d.state,w.status,EXISTS(SELECT 1 FROM work_native_controls c WHERE c.work=d.work
        AND c.turn=d.turn AND c.intent IN('cancel','detach') AND c.state IN('pending','writing','unknown','sent')) AS asked
        FROM work_delegations d JOIN work_nodes w ON w.id=d.work WHERE d.work=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    let relationship: String = row.try_get("relationship")?;
    let state: String = row.try_get("state")?;
    let current: String = row.try_get("status")?;
    let release = status == "released" || relationship == "observe";
    let (intent, closing) = if release {
        // Yuki's relationship ended, not the native work (upstream `manage_external`).
        ("detach", "cancelled")
    } else {
        ("cancel", status)
    };
    // A cleanup still the device's to answer is never asked twice.
    let control = if LET_GO.contains(&state.as_str()) || row.try_get::<bool, _>("asked")? {
        None
    } else {
        Some(
            control(
                conn,
                id,
                issuer,
                exec,
                key,
                intent,
                json!({"reason":reason}),
                None,
            )
            .await?,
        )
    };
    if CLOSED.contains(&current.as_str())
        && (current != "failed" || release || closing != "cancelled")
    {
        return Ok(json!({"work_id":id,"status":current,"delegation":state,"control":control}));
    }
    tree::terminal(conn, id, exec, key, closing, reason).await?;
    retire_questions(conn, id).await?;
    sqlx::query("UPDATE work_delegations SET reason=?,ended=NULL WHERE work=?")
        .bind(Some(reason).filter(|r| !r.is_empty()))
        .bind(id)
        .execute(&mut *conn)
        .await?;
    release_above(conn, id).await?;
    let status: String = sqlx::query_scalar("SELECT status FROM work_nodes WHERE id=?")
        .bind(id)
        .fetch_one(conn)
        .await?;
    Ok(json!({"work_id":id,"status":status,"delegation":state,"control":control}))
}

async fn suspended(conn: &mut SqliteConnection, id: &str) -> Result<bool> {
    Ok(
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_suspensions WHERE work=?)")
            .bind(id)
            .fetch_one(conn)
            .await?,
    )
}
/// What pausing a record, or taking a paused one up, tells: only Yuki's reactions changed. The device's
/// run and its outstanding turn are as they were (upstream `_manage_native_pause`).
pub(super) async fn unchanged(
    conn: &mut SqliteConnection,
    id: &str,
    status: &str,
    remaining: Vec<Value>,
) -> Result<Value> {
    let state: String = sqlx::query_scalar("SELECT state FROM work_delegations WHERE work=?")
        .bind(id)
        .fetch_one(conn)
        .await?;
    Ok(json!({"id":id,"work_id":id,"status":status,
        "native_pending":!LET_GO.contains(&state.as_str()),"native_action":"unchanged","remaining":remaining}))
}

/// A fresh round belongs to the resumer in the same conversation generation.
/// Waiters on the previous round watch its result independently of parentage.
pub async fn resume(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    op: &str,
    id: &str,
    text: Option<&str>,
) -> Result<Value> {
    let r = record(conn, s, id).await?;
    if !CLOSED.contains(&r.status.as_str()) && suspended(conn, id).await? {
        // Its turn went on meanwhile: what it asked is told now, and nothing is prompted again.
        sqlx::query("DELETE FROM work_suspensions WHERE work=?")
            .bind(id)
            .execute(&mut *conn)
            .await?;
        let remaining = unanswered(conn, id).await?;
        let status = if remaining.is_empty() {
            "waiting_external"
        } else {
            "waiting_user"
        };
        let mut told = unchanged(conn, id, status, remaining).await?;
        if let Some(text) = text.filter(|t| !t.trim().is_empty())
            && r.relationship != "observe"
        {
            told["instruction"] = message(conn, s, exec, op, id, text, None, None, None).await?;
        }
        return Ok(told);
    }
    if share_ended(conn, id).await? {
        return Err(Refused::new("device_not_authorized", "该实例的共享已结束").into());
    }
    if r.relationship == "observe" {
        return Err(Refused::new("observe_only", "观察关系不能续接").into());
    }
    let resumer = s
        .work
        .as_deref()
        .ok_or_else(|| Refused::new("task_required", "续接委派须在当前任务下进行"))?;
    let text = text.filter(|t| !t.trim().is_empty()).unwrap_or("继续");
    let key = format!("{exec}:{op}");
    if !CLOSED.contains(&r.status.as_str()) {
        // A live record takes the text as more input of its current turn and keeps its owner.
        let key = control(
            conn,
            id,
            Some(resumer),
            exec,
            &key,
            "queue",
            json!({"text":text}),
            None,
        )
        .await?;
        return Ok(
            json!({"work_id":id,"status":"active","parent_work_id":r.parent,"transferred":false,"control":key}),
        );
    }
    if r.status == "cancelled" {
        return Err("resume_work_not_authorized".into());
    }
    // The closed turn's cancel or detach is still the device's to confirm: a new turn now could be
    // stopped by it.
    if !LET_GO.contains(&r.state.as_str()) {
        return Err(Refused::new(
            "session_release_pending",
            "设备还没有放开这个委派的会话；等它确认后再续接",
        )
        .into());
    }
    let (device, agent, session): (String, String, Option<String>) =
        sqlx::query_as("SELECT device,agent,session FROM work_delegations WHERE work=?")
            .bind(id)
            .fetch_one(&mut *conn)
            .await?;
    if let Some(session) = &session {
        conflict(conn, &device, &agent, session, Some(id)).await?;
    }
    if session.is_none()
        && let Some(prompt) = sqlx::query_scalar::<_, String>(
            "SELECT key FROM work_native_controls WHERE work=? AND intent='prompt'
             AND state!='refused' ORDER BY rowid LIMIT 1",
        )
        .bind(id)
        .fetch_optional(&mut *conn)
        .await?
    {
        return Err(Refused::new("session_unknown", "等待设备确认原会话")
            .with("control", json!(prompt))
            .into());
    }
    let transfer: bool = sqlx::query_scalar("WITH generation(work,window) AS(
        SELECT w.id,coalesce(t.window,1) FROM work_nodes w LEFT JOIN main_turns t
          ON t.execution=w.owner_execution WHERE w.id IN(?1,?2))
        SELECT coalesce((SELECT parent FROM work_nodes WHERE id=?1),'')!=?2
         AND EXISTS(SELECT 1 FROM work_nodes WHERE id=?2 AND status='active')
         AND (SELECT entry FROM work_nodes WHERE id=?1)=(SELECT entry FROM work_nodes WHERE id=?2)
         AND (SELECT window FROM generation WHERE work=?1)=(SELECT window FROM generation WHERE work=?2)")
        .bind(id).bind(resumer).fetch_one(&mut *conn).await?;
    // The resume holds only once the device has its prompt: what it changes is kept on the prompt,
    // and restored exactly if the device definitely refuses it.
    let undo: String = sqlx::query_scalar("SELECT json_object('parent',w.parent,'root',w.root,'budget',w.budget,'status',w.status,'summary',w.summary,
        'terminal_operation',w.terminal_operation,'updated',w.updated,'state',d.state,'reason',d.reason,'turn',d.turn,'ended',d.ended)
        FROM work_nodes w JOIN work_delegations d ON d.work=w.id WHERE w.id=?")
        .bind(id).fetch_one(&mut *conn).await?;
    if transfer {
        sqlx::query("UPDATE work_nodes SET parent=?2,root=(SELECT root FROM work_nodes WHERE id=?2),budget=(SELECT budget FROM work_nodes WHERE id=?2) WHERE id=?1")
            .bind(id).bind(resumer).execute(&mut *conn).await?;
    }
    sqlx::query("UPDATE work_nodes SET status='active',summary=NULL,terminal_operation=NULL,updated=? WHERE id=?")
        .bind(tree::tick()?).bind(id).execute(&mut *conn).await?;
    sqlx::query("UPDATE work_delegations SET state='dispatching',reason=NULL WHERE work=?")
        .bind(id)
        .execute(&mut *conn)
        .await?;
    let key = control(
        conn,
        id,
        Some(resumer),
        exec,
        &key,
        "prompt",
        json!({"text":text}),
        None,
    )
    .await?;
    sqlx::query("UPDATE work_native_controls SET undo=? WHERE key=? AND undo IS NULL")
        .bind(undo)
        .bind(&key)
        .execute(&mut *conn)
        .await?;
    open_turn(conn, id, &key).await?;
    let parent: Option<String> = sqlx::query_scalar("SELECT parent FROM work_nodes WHERE id=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    Ok(
        json!({"work_id":id,"status":"dispatching","parent_work_id":parent,"transferred":transfer,"control":key}),
    )
}

/// get_tasks(id=record): the record's executor facts, open requests and timeline. Every timeline
/// object shown to this paid request keeps this execution as a reader.
pub(super) async fn card(
    conn: &mut SqliteConnection,
    exec: &str,
    id: &str,
    limit: Option<i64>,
    cursor: Option<&str>,
) -> Result<Value> {
    let d = sqlx::query("SELECT * FROM work_delegations WHERE work=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    let prefix = format!("timeline:{id}:");
    let before = cursor
        .map(|value| {
            value
                .strip_prefix(&prefix)
                .and_then(|n| n.parse::<i64>().ok())
                .filter(|n| *n > 0)
                .ok_or("invalid_delegation_cursor")
        })
        .transpose()?;
    let limit = limit.unwrap_or(20).clamp(1, 50);
    let boundary: Option<(Option<i64>, i64)> = sqlx::query_as(
        "SELECT b.settled_by,
            (SELECT count(*) FROM work_delegation_events e
             WHERE e.work=b.work AND e.sequence>b.through_event)
         FROM work_result_boundaries b JOIN work_nodes n ON n.id=b.work
         WHERE b.work=? AND b.terminal_operation=n.terminal_operation
           AND n.status IN('completed','failed','cancelled')",
    )
    .bind(id)
    .fetch_optional(&mut *conn)
    .await?;
    let events = sqlx::query(
        "SELECT e.sequence,e.event_key,e.kind,e.late,e.object,o.body FROM work_delegation_events e
         LEFT JOIN work_protocol_objects o ON o.digest=e.object
         WHERE e.work=?1 AND (?2 IS NULL OR e.sequence<?2) ORDER BY e.sequence DESC LIMIT ?3",
    )
    .bind(id)
    .bind(before)
    .bind(limit + 1)
    .fetch_all(&mut *conn)
    .await?;
    let mut timeline = Vec::new();
    let mut next = None;
    for e in events.iter().take(limit as usize).rev() {
        let sequence: i64 = e.try_get("sequence")?;
        if timeline.is_empty() && events.len() > limit as usize {
            next = Some(format!("{prefix}{sequence}"));
        }
        let body: Option<String> = e.try_get("body")?;
        if body.is_some() {
            sqlx::query("INSERT OR IGNORE INTO work_protocol_refs VALUES(?,?,'reader')")
                .bind(e.try_get::<String, _>("object")?)
                .bind(exec)
                .execute(&mut *conn)
                .await?;
        }
        let mut item = json!({"event_key":e.try_get::<String,_>("event_key")?,"kind":e.try_get::<String,_>("kind")?,
            "late":e.try_get::<bool,_>("late")?,"payload":body.as_deref().map(serde_json::from_str::<Value>).transpose()?});
        if boundary.and_then(|(marker, _)| marker) == Some(sequence) {
            item["result"] = json!(true);
        }
        timeline.push(item);
    }
    let scope: Option<String> = d.try_get("scope")?;
    let mut card = json!({"executor":{"agent":d.try_get::<String,_>("agent")?,"device":d.try_get::<String,_>("device")?},
        "session":d.try_get::<Option<String>,_>("session")?,"fork_from":d.try_get::<Option<String>,_>("fork_from")?,
        "cwd":d.try_get::<Option<String>,_>("cwd")?,
        "relationship":d.try_get::<String,_>("relationship")?,"scope":scope.as_deref().map(serde_json::from_str::<Value>).transpose()?,
        "state":d.try_get::<String,_>("state")?,"reason":d.try_get::<Option<String>,_>("reason")?,
        "requests":unanswered(conn,id).await?,"timeline":timeline,"next_cursor":next});
    if let Some((_, count)) = boundary {
        card["after_result"] = json!({"events":count});
    }
    Ok(card)
}

/// The execution a record's results are delivered from: the one whose control opened its turn.
async fn origin(conn: &mut SqliteConnection, id: &str) -> Result<String> {
    Ok(sqlx::query_scalar("SELECT c.execution FROM work_delegations d JOIN work_native_controls c ON c.key=d.turn WHERE d.work=?")
        .bind(id).fetch_one(conn).await?)
}
/// Hit the terms of `waiter`'s armed wait on `record`, in the transaction that gave it the input.
async fn signal(conn: &mut SqliteConnection, waiter: &str, record: &str, hit: &str) -> Result<()> {
    sqlx::query("UPDATE work_wait_terms SET hit=? WHERE kind='owned_run' AND target=? AND hit IS NULL AND wait IN(SELECT id FROM work_waits WHERE work=? AND state='armed')")
        .bind(hit).bind(record).bind(waiter).execute(conn).await?;
    Ok(())
}
async fn live(conn: &mut SqliteConnection, work: &str) -> Result<bool> {
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_nodes WHERE id=? AND status IN('active','need_input','queued'))")
        .bind(work).fetch_one(conn).await?)
}
/// Whether an answer of the record's parent in its current turn is still open or in flight.
async fn blocked(conn: &mut SqliteConnection, id: &str) -> Result<bool> {
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_delegation_requests r JOIN work_delegations d ON d.work=r.work AND d.turn=r.turn
        WHERE r.work=? AND r.answer_state IN('open','answering') AND r.answer_at!='native_terminal')")
        .bind(id).fetch_one(conn).await?)
}
/// The device let the session go: the record no longer holds it, and an accepted completion above
/// it may commit.
async fn let_go(conn: &mut SqliteConnection, id: &str, state: &str) -> Result<()> {
    sqlx::query("UPDATE work_delegations SET state=? WHERE work=? AND state NOT IN('completed','failed','cancelled','released')")
        .bind(state)
        .bind(id)
        .execute(&mut *conn)
        .await?;
    release_above(conn, id).await
}
/// The device names the session it created for the record (its receipt's session, its journal's
/// session_id): the record owns it from now on. A second live owner of that session fails the
/// unique owner index, and the event with it.
async fn bind(conn: &mut SqliteConnection, id: &str, payload: &Value) -> Result<()> {
    if let Some(session) = payload["session"]
        .as_str()
        .or(payload["session_id"].as_str())
    {
        sqlx::query("UPDATE work_delegations SET session=? WHERE work=? AND session IS NULL")
            .bind(session)
            .bind(id)
            .execute(conn)
            .await?;
    }
    Ok(())
}
/// How a native event ends its turn, if it does. The producer's own execution status decides (a
/// Codex continuous watch reports turn/completed as progress with execution_status); a bare
/// turn_end is a completed turn.
fn ended(kind: &str, payload: &Value) -> Option<&'static str> {
    if !matches!(
        kind,
        "progress" | "turn_end" | "completed" | "failed" | "cancelled"
    ) {
        return None;
    }
    match payload["execution_status"].as_str() {
        Some("completed") => Some("completed"),
        Some("failed") => Some("failed"),
        Some("cancelled") => Some("cancelled"),
        _ => match kind {
            "turn_end" | "completed" => Some("completed"),
            "failed" => Some("failed"),
            "cancelled" => Some("cancelled"),
            _ => None,
        },
    }
}

/// A native event for a record, from the plugin holding the device's connection. It is accepted
/// once the core commits it; the same key again is a replay.
pub async fn event(
    conn: &mut SqliteConnection,
    plugin: &str,
    device: &str,
    method: &str,
    args: &Value,
) -> Result<Value> {
    let id = args["operation"].as_str().ok_or("operation_required")?;
    let key = args["event_key"].as_str().ok_or("event_key_required")?;
    let row = sqlx::query("SELECT d.relationship,d.turn,w.status,w.parent FROM work_delegations d JOIN work_nodes w ON w.id=d.work WHERE d.work=? AND d.plugin=? AND d.device=?")
        .bind(id).bind(plugin).bind(device).fetch_optional(&mut *conn).await?
        .ok_or("original_operation_required")?;
    let payload = &args["payload"];
    let fingerprint = format!("{:x}", Sha256::digest(payload.to_string()));
    let old: Option<String> = sqlx::query_scalar(
        "SELECT fingerprint FROM work_delegation_events WHERE work=? AND event_key=?",
    )
    .bind(id)
    .bind(key)
    .fetch_optional(&mut *conn)
    .await?;
    if let Some(old) = old {
        if method == "native.notify" && old != fingerprint {
            return Err("native_event_conflict".into());
        }
        return Ok(json!({"accepted":true,"replay":true}));
    }
    if method == "native.queryAck" {
        return Ok(json!({"accepted":false}));
    }
    let relationship: String = row.try_get("relationship")?;
    let turn: Option<String> = row.try_get("turn")?;
    let status: String = row.try_get("status")?;
    let parent: Option<String> = row.try_get("parent")?;
    let kind = payload["kind"].as_str().unwrap_or("progress");
    let closed = CLOSED.contains(&status.as_str());
    let named = payload["control"].as_str();
    // A receipt names the control it settles. Any other event moves the record only when it names
    // the record's current turn; one that names no turn only enters the timeline.
    let current = kind == "control_receipt" || (named.is_some() && named == turn.as_deref());
    let late = closed || (kind != "control_receipt" && named.is_some() && !current);
    // A revoked run still owes settlement for its original controls. Preserve
    // the original fingerprint for duplicate detection, but discard new text,
    // questions and result bodies before storing the public timeline.
    let revoked = share_ended(conn, id).await?;
    let redacted;
    let payload = if revoked {
        redacted = json!({"kind":kind,"control":named,"execution_status":ended(kind,payload),
                         "outcome":lifecycle(said(payload))});
        &redacted
    } else {
        payload
    };
    let body = payload.to_string();
    let object = format!("{:x}", Sha256::digest(&body));
    let now = tree::tick()?;
    sqlx::query("INSERT INTO work_protocol_objects VALUES(?,?,?,?) ON CONFLICT(digest) DO NOTHING")
        .bind(&object)
        .bind(&body)
        .bind(body.len() as i64)
        .bind(now)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT INTO work_delegation_events(work,event_key,kind,object,fingerprint,late,received) VALUES(?,?,?,?,?,?,?)")
        .bind(id)
        .bind(key)
        .bind(kind)
        .bind(&object)
        .bind(&fingerprint)
        .bind(late)
        .bind(now)
        .execute(&mut *conn)
        .await?;
    // A closed record takes no new ref (trigger work_protocol_refs_open): GC reclaims its late objects.
    sqlx::query("INSERT OR IGNORE INTO work_protocol_refs VALUES(?,?,'work')")
        .bind(&object)
        .bind(id)
        .execute(&mut *conn)
        .await?;
    let accepted = json!({"accepted":true,"replay":false,"late":late});
    if revoked && kind == "request" {
        return Ok(accepted);
    }
    if kind == "control_receipt" {
        let control = named.ok_or("control_required")?;
        return settle(conn, id, control, payload, said(&args["payload"]))
            .await
            .map(|_| accepted);
    }
    let (Some(turn), true) = (turn, current) else {
        return Ok(accepted);
    };
    if let Some(outcome) = ended(kind, payload) {
        bind(conn, id, payload).await?;
        turn_over(conn, id, kind, key, outcome, payload).await?;
        return Ok(accepted);
    }
    if closed {
        return Ok(accepted);
    }
    let observe = relationship == "observe";
    match kind {
        "request" => {
            let permission = payload["permission_id"]
                .as_str()
                .ok_or("permission_id_required")?;
            let mut answer_at = if observe {
                "native_terminal"
            } else {
                payload["answer_at"].as_str().unwrap_or("yuki_or_user")
            };
            if answer_at == "yuki_or_user"
                && payload["request"].as_str().unwrap_or("permission") == "permission"
                && sqlx::query_scalar::<_, bool>(
                    "SELECT EXISTS(SELECT 1 FROM agent_share_runs WHERE work=?)",
                )
                .bind(id)
                .fetch_one(&mut *conn)
                .await?
            {
                answer_at = "deny_only";
            }
            let fresh = sqlx::query(
                "INSERT OR IGNORE INTO work_delegation_requests VALUES(?,?,?,?,?,?,?,'open')",
            )
            .bind(id)
            .bind(&turn)
            .bind(permission)
            .bind(payload["request"].as_str().unwrap_or("permission"))
            .bind(payload["tool"].as_str())
            .bind(answer_at)
            .bind(now)
            .execute(&mut *conn)
            .await?
            .rows_affected()
                > 0;
            if observe || !fresh || answer_at == "native_terminal" {
                return Ok(accepted);
            }
            sqlx::query("UPDATE work_delegations SET state='waiting_parent' WHERE work=?")
                .bind(id)
                .execute(&mut *conn)
                .await?;
            // A paused record keeps the question: its resume reads it out.
            if let Some(parent) = parent.as_deref()
                && live(conn, parent).await?
                && !suspended(conn, id).await?
            {
                let from = origin(conn, id).await?;
                let card = json!({"work_id":id,"request":{"permission_id":permission,"kind":payload["request"],
                    "tool":payload["tool"],"answer_at":answer_at,"detail":payload["detail"]}});
                // A request is its turn's: a later turn may reuse its permission ID for a new one.
                let asked = format!("request:{id}:{turn}:{permission}");
                mailbox::put(
                    conn,
                    parent,
                    &from,
                    &asked,
                    "delegation_request",
                    &card.to_string(),
                    None,
                )
                .await?;
                signal(conn, parent, id, &format!("request:{permission}")).await?;
                // A question for the parent wakes an accepted completion, as a returned result does.
                ask_deferred(conn, parent, &asked).await?;
            }
        }
        // The native terminal answered a request itself (the Codex producer's
        // serverRequest/resolved, naming the request's ID).
        "progress" if payload["native_method"] == "serverRequest/resolved" => {
            let permission = match &payload["native"]["requestId"] {
                Value::String(id) => id.clone(),
                Value::Number(id) => id.to_string(),
                _ => return Ok(accepted),
            };
            if let Effect::Request(state) = rule("respond", Said::Resolved).effect {
                answer(conn, id, &turn, &permission, state, true).await?;
            }
        }
        "unknown" => {
            // Unknown is not failed: the record keeps its session and its owner.
            sqlx::query("UPDATE work_delegations SET state='unknown',reason=? WHERE work=?")
                .bind(payload["reason"].as_str().unwrap_or("native_state_unknown"))
                .bind(id)
                .execute(&mut *conn)
                .await?;
        }
        "running" => {
            sqlx::query(
                "UPDATE work_delegations SET state='running' WHERE work=? AND state='dispatching'",
            )
            .bind(id)
            .execute(&mut *conn)
            .await?;
            bind(conn, id, payload).await?;
        }
        _ => {}
    }
    Ok(accepted)
}

/// The record's current turn ended natively, as the event or receipt `said` reports it under
/// `source` (an event's key, or the control's). An observation tells the conversation that watches
/// it; a record Yuki closed first lets its session go; any other record ends now, or once the last
/// answer it waited on settles.
async fn turn_over(
    conn: &mut SqliteConnection,
    id: &str,
    kind: &str,
    source: &str,
    outcome: &str,
    said: &Value,
) -> Result<()> {
    let (relationship, notify, status): (String, bool, String) = sqlx::query_as("SELECT d.relationship,d.notify_turn_end,w.status FROM work_delegations d JOIN work_nodes w ON w.id=d.work WHERE d.work=?")
        .bind(id).fetch_one(&mut *conn).await?;
    let closed = CLOSED.contains(&status.as_str());
    let text = said["text"].as_str().unwrap_or_default();
    if relationship == "observe" {
        // #639: a failed observed turn always goes back to the conversation that watches it, a
        // finished one when asked. Nothing goes to the observed session.
        if !closed && (outcome == "failed" || notify) && !suspended(conn, id).await? {
            notice(conn, id, &format!("turn:{id}:{source}"), text).await?;
        }
        return Ok(());
    }
    if closed {
        // Yuki closed the record first; the device's own end of the turn lets its session go.
        return let_go(conn, id, outcome).await;
    }
    let end = json!({"key":format!("{kind}:{id}:{source}"),"outcome":outcome,"summary":text,"reason":said["reason"]});
    // A turn that completes while an answer it waited on is open or in flight has not finished the
    // record: its end applies when the last of them settles.
    if outcome == "completed" && blocked(conn, id).await? {
        sqlx::query("UPDATE work_delegations SET ended=? WHERE work=?")
            .bind(end.to_string())
            .bind(id)
            .execute(&mut *conn)
            .await?;
        return Ok(());
    }
    finish(conn, id, &end).await
}
/// The request `permission` of the record's turn `turn` is now `state`. A receipt moves only an
/// answer in flight; the native side's own resolution also closes one still open. A request no
/// longer waited on may let the turn's end apply.
async fn answer(
    conn: &mut SqliteConnection,
    id: &str,
    turn: &str,
    permission: &str,
    state: &str,
    native: bool,
) -> Result<()> {
    if native {
        // A resolution can arrive before the corresponding request. Retain its turn-scoped key.
        sqlx::query("INSERT OR IGNORE INTO work_delegation_requests VALUES(?,?,?,'permission',NULL,'native_terminal',?,'resolved')")
            .bind(id).bind(turn).bind(permission).bind(tree::tick()?).execute(&mut *conn).await?;
    }
    let state = if state == "open" && share_ended(conn, id).await? {
        "resolved"
    } else {
        state
    };
    let changed = sqlx::query("UPDATE work_delegation_requests SET answer_state=?1 WHERE work=?2 AND turn=?3 AND permission=?4
        AND (answer_state='answering' OR (?5 AND answer_state='open'))")
        .bind(state).bind(id).bind(turn).bind(permission).bind(native).execute(&mut *conn).await?;
    sync_questions(conn, id).await?;
    if state != "open" {
        recompute(conn, id).await?;
    } else if changed.rows_affected() > 0 && live(conn, id).await? && !suspended(conn, id).await? {
        let parent: Option<String> = sqlx::query_scalar("SELECT parent FROM work_nodes WHERE id=?")
            .bind(id)
            .fetch_one(&mut *conn)
            .await?;
        if let Some(parent) = parent {
            ask_deferred(conn, &parent, &format!("retry:{id}:{turn}:{permission}")).await?;
        }
    }
    Ok(())
}

async fn sync_questions(conn: &mut SqliteConnection, id: &str) -> Result<()> {
    sqlx::query("UPDATE work_delegations SET state=CASE WHEN EXISTS(
        SELECT 1 FROM work_delegation_requests r WHERE r.work=work_delegations.work
        AND r.turn=work_delegations.turn AND r.answer_state='open' AND r.answer_at!='native_terminal')
        THEN 'waiting_parent' WHEN state='waiting_parent' THEN 'running' ELSE state END
        WHERE work=? AND relationship!='observe' AND state NOT IN('completed','failed','cancelled','released')")
        .bind(id).execute(conn).await?;
    Ok(())
}

async fn retire_questions(conn: &mut SqliteConnection, id: &str) -> Result<()> {
    sqlx::query(
        "UPDATE work_delegation_requests SET answer_state='resolved'
        WHERE work=? AND answer_state IN('open','answering')",
    )
    .bind(id)
    .execute(&mut *conn)
    .await?;
    sync_questions(conn, id).await
}

/// The record's turn ended with nothing left to answer: it closes, its parent hears once, and a parent
/// whose accepted completion waited reads that result, else the completions above are recomputed, all in
/// this transaction. A record its Work already closed never comes here: its device only lets it go.
async fn finish(conn: &mut SqliteConnection, id: &str, end: &Value) -> Result<()> {
    let from = origin(conn, id).await?;
    retire_questions(conn, id).await?;
    let key = end["key"].as_str().ok_or("lost turn end")?;
    let outcome = end["outcome"].as_str().ok_or("lost turn end")?;
    tree::terminal(
        conn,
        id,
        &from,
        key,
        outcome,
        end["summary"].as_str().unwrap_or_default(),
    )
    .await?;
    sqlx::query("UPDATE work_delegations SET state=?,reason=?,ended=NULL WHERE work=?")
        .bind(outcome)
        .bind(end["reason"].as_str())
        .bind(id)
        .execute(&mut *conn)
        .await?;
    if returned(conn, id, key).await? {
        return Ok(());
    }
    release_above(conn, id).await
}
/// #924: the result of `id` came back under a parent whose accepted completion waits. That parent's
/// model has not seen it, so the parent is asked once more and its completion is decided again; true
/// is returned. A parent whose source was forgotten is not asked: what it accepted still commits. Nor is a
/// paused one: it reads the result once it is resumed.
pub(super) async fn returned(conn: &mut SqliteConnection, id: &str, key: &str) -> Result<bool> {
    let waited: Option<(String, String)> = sqlx::query_as(
        "SELECT c.work,c.execution FROM work_deferred_completions c JOIN work_nodes w ON w.id=c.work
         WHERE c.work=(SELECT parent FROM work_nodes WHERE id=?) AND w.goal IS NOT NULL
         AND NOT EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=w.id)",
    )
    .bind(id)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((parent, exec)) = waited else {
        return Ok(false);
    };
    if crate::host::terminal_work::forgotten(conn, &exec, Some(&parent)).await? {
        return Ok(false);
    }
    let run: Option<String> = sqlx::query_scalar(
        "SELECT execution FROM work_runs WHERE work=? ORDER BY rowid DESC LIMIT 1",
    )
    .bind(id)
    .fetch_optional(&mut *conn)
    .await?;
    // Somebody else holds the account it was asked from: the Work above reads nothing more, and its finish stands
    // as it was accepted.
    if let Some(run) = run
        && crate::runtime::effects::handed_on(conn, &run)
            .await?
            .is_some()
        && crate::runtime::effects::authorize_resume(conn, &exec)
            .await
            .is_err()
    {
        return Ok(false);
    }
    ask_deferred(conn, &parent, &format!("result:{id}:{key}")).await?;
    Ok(true)
}
/// The last blocker of a turn that already ended is gone: the end applies now.
async fn recompute(conn: &mut SqliteConnection, id: &str) -> Result<()> {
    let ended: Option<String> =
        sqlx::query_scalar("SELECT ended FROM work_delegations WHERE work=?")
            .bind(id)
            .fetch_one(&mut *conn)
            .await?;
    if let Some(ended) = ended
        && !blocked(conn, id).await?
    {
        finish(conn, id, &serde_json::from_str(&ended)?).await?;
    }
    Ok(())
}

/// Whether a native run under `work`, at any depth, still holds its session, a delegation record the
/// device has not let go, a command in its tree that a finish waits for still runs, a worker under it is
/// at a turn, or a Work under it is reading what its own accepted completion had not seen. A worker that
/// waits, is paused or has not begun holds nothing (upstream `_owned_execution_clause`).
async fn holds(conn: &mut SqliteConnection, work: &str) -> Result<bool> {
    if crate::host::terminal_work::holds(conn, work).await? {
        return Ok(true);
    }
    Ok(sqlx::query_scalar("WITH RECURSIVE below(id) AS(SELECT id FROM work_nodes WHERE parent=?1
        UNION SELECT w.id FROM work_nodes w JOIN below b ON w.parent=b.id)
        SELECT EXISTS(SELECT 1 FROM below b JOIN work_delegations d ON d.work=b.id
        WHERE d.relationship!='observe' AND d.state NOT IN('completed','failed','cancelled','released'))
        OR EXISTS(SELECT 1 FROM below b JOIN work_runs r ON r.work=b.id JOIN executions x ON x.id=r.execution
        JOIN work_nodes w ON w.id=b.id
        WHERE w.status='active' AND NOT x.cancelled AND NOT EXISTS(SELECT 1 FROM work_held h WHERE h.work=b.id)
        AND (x.state='running' OR (x.state='pending' AND substr(r.occurrence,1,9)='resettle:')))")
        .bind(work).fetch_one(conn).await?)
}
/// #712: `work` finished, and its finish was accepted. While a native run under it still holds its
/// session the finish waits, stored with its operation and result; true is returned.
pub async fn defer(
    conn: &mut SqliteConnection,
    work: &str,
    exec: &str,
    op: &str,
    summary: &str,
) -> Result<bool> {
    if !holds(conn, work).await? {
        return Ok(false);
    }
    sqlx::query(
        "INSERT INTO work_deferred_completions VALUES(?,?,?,?) ON CONFLICT(work) DO UPDATE
        SET execution=excluded.execution,operation=excluded.operation,summary=excluded.summary",
    )
    .bind(work)
    .bind(exec)
    .bind(op)
    .bind(kept(conn, exec, work, summary).await?)
    .execute(conn)
    .await?;
    Ok(true)
}
/// The words of a finish, or none when a source of the turn that wrote them or of its Work is gone.
async fn kept<'a>(
    conn: &mut SqliteConnection,
    exec: &str,
    work: &str,
    summary: &'a str,
) -> Result<&'a str> {
    let forgotten = crate::host::terminal_work::forgotten(conn, exec, Some(work)).await?;
    Ok(if forgotten { "" } else { summary })
}
/// The Works whose accepted finish waits for nothing any more, once the turn that finished them is over.
pub(super) async fn releasable(conn: &mut SqliteConnection) -> Result<Vec<String>> {
    let waiting: Vec<String> = sqlx::query_scalar(
        "SELECT c.work FROM work_deferred_completions c JOIN work_nodes w ON w.id=c.work JOIN executions x ON x.id=c.execution
         WHERE w.status IN('active','need_input','queued') AND x.state NOT IN('pending','running')
         AND NOT EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=c.work)",
    )
    .fetch_all(&mut *conn)
    .await?;
    let mut free = vec![];
    for work in waiting {
        if !holds(conn, &work).await? {
            free.push(work);
        }
    }
    Ok(free)
}
/// #712: the accepted completions above `id` commit, nearest first, once nothing under each still
/// holds them. They commit as accepted: no model request is made for them.
pub(super) async fn release_above(conn: &mut SqliteConnection, id: &str) -> Result<()> {
    let parent = sqlx::query_scalar("SELECT parent FROM work_nodes WHERE id=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    release_chain(conn, parent).await
}

/// A command `work` launched ended: the completions it held may commit.
pub(super) async fn release(conn: &mut SqliteConnection, work: &str) -> Result<()> {
    release_chain(conn, Some(work.into())).await
}

async fn release_chain(conn: &mut SqliteConnection, mut next: Option<String>) -> Result<()> {
    while let Some(work) = next {
        // Whatever holds this Work holds every Work above it.
        if holds(conn, &work).await? {
            return Ok(());
        }
        let waited: Option<(String, String, String)> = sqlx::query_as(
            "SELECT execution,operation,summary FROM work_deferred_completions c WHERE work=?
             AND NOT EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=c.work)",
        )
        .bind(&work)
        .fetch_optional(&mut *conn)
        .await?;
        if let Some((exec, op, summary)) = waited {
            // Looked at again here: the source may have been forgotten in a way that left the words.
            let summary = kept(conn, &exec, &work, &summary).await?;
            tree::terminal(conn, &work, &exec, &op, "completed", summary).await?;
            // That finish is itself a result its own parent has not seen.
            if returned(conn, &work, &format!("{exec}:{op}")).await? {
                return Ok(());
            }
        }
        next = sqlx::query_scalar("SELECT parent FROM work_nodes WHERE id=?")
            .bind(&work)
            .fetch_one(&mut *conn)
            .await?;
    }
    Ok(())
}
/// A Work whose accepted completion waits is asked a new question: it wakes to answer, and its
/// completion is decided again when it next finishes.
async fn ask_deferred(conn: &mut SqliteConnection, work: &str, key: &str) -> Result<()> {
    let waited: Option<String> =
        sqlx::query_scalar("SELECT execution FROM work_deferred_completions c WHERE work=? AND NOT EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=c.work)")
            .bind(work)
            .fetch_optional(&mut *conn)
            .await?;
    if let Some(exec) = waited {
        // The wake supersedes the deferred finish.
        tree::wake(conn, work, &exec, &format!("resettle:{key}")).await?;
    }
    Ok(())
}

/// One ordinary Main in an observation's original conversation tells the user what its observed
/// session did (#639). It sends nothing to that session.
async fn notice(conn: &mut SqliteConnection, id: &str, key: &str, text: &str) -> Result<()> {
    let (exec, profile): (String, String) =
        sqlx::query_as("SELECT owner_execution,profile FROM work_nodes WHERE id=?")
            .bind(id)
            .fetch_one(&mut *conn)
            .await?;
    let cfg: Config = serde_json::from_str(&profile)?;
    let actor: String =
        sqlx::query_scalar("SELECT coalesce(original_actor,origin) FROM executions WHERE id=?")
            .bind(&exec)
            .fetch_one(&mut *conn)
            .await?;
    let s = tree::scope(conn, &exec, &actor, false).await?;
    let goal = format!(
        "告诉用户观察记录 {id} 的新情况：只说明发生了什么、在哪里处理；不向被观察的会话发送输入，也不回答或拒绝它的请求。"
    );
    let told = tree::create(conn, &cfg, &exec, &s, &goal, None, false).await?;
    mailbox::put(
        conn,
        &told,
        &exec,
        key,
        "observation",
        &format!("观察记录 {id} 的回合结束了：{text}"),
        None,
    )
    .await?;
    tree::wake(conn, &told, &exec, key).await?;
    Ok(())
}

/// What became of a control, once a receipt `said` something of it: the row of `rule` for its
/// intent. Its state, the input it owes the issuing Work and its effect on the record commit in one
/// transaction (#670), the input first, so the issuer still hears while whatever the effect
/// releases waits on it. A control already settled or refused stays as it is.
async fn settle(
    conn: &mut SqliteConnection,
    id: &str,
    key: &str,
    receipt: &Value,
    said: Said,
) -> Result<()> {
    let row = sqlx::query("SELECT c.issuer,c.execution,c.intent,c.body,c.turn,c.state,c.undo,d.turn=c.turn AS current
        FROM work_native_controls c JOIN work_delegations d ON d.work=c.work WHERE c.key=? AND c.work=?")
        .bind(key).bind(id).fetch_optional(&mut *conn).await?.ok_or("unknown_control")?;
    let state: String = row.try_get("state")?;
    // A receipt for a control not yet written is not about it; only a refusal at the pipe is.
    if matches!(state.as_str(), "settled" | "refused")
        || (state == "pending" && said != Said::Refused)
    {
        return Ok(());
    }
    let intent: String = row.try_get("intent")?;
    let rule = rule(&intent, said);
    match rule.state {
        "unknown" => return Ok(()),
        "sent" => {
            sqlx::query("UPDATE work_native_controls SET state='sent' WHERE key=? AND state IN('writing','unknown')")
                .bind(key)
                .execute(&mut *conn)
                .await?;
            return Ok(());
        }
        _ => {}
    }
    // Journal reads and plugin refusals can bypass the native event path.
    let redacted;
    let receipt = if share_ended(conn, id).await? {
        redacted = json!({"outcome":lifecycle(said)});
        &redacted
    } else {
        receipt
    };
    sqlx::query("UPDATE work_native_controls SET receipt=?,state=? WHERE key=?")
        .bind(receipt.to_string())
        .bind(rule.state)
        .bind(key)
        .execute(&mut *conn)
        .await?;
    #[cfg(test)]
    crate::store::tests::commit_barrier("control-receipt-written").await;
    // The issuer hears before the effect, which may release the finish it deferred (#712).
    if rule.state == "refused"
        && let Some(issuer) = row.try_get::<Option<String>, _>("issuer")?
        && live(conn, &issuer).await?
    {
        let exec: String = row.try_get("execution")?;
        let told = if said == Said::Refused {
            "refused"
        } else {
            receipt["outcome"].as_str().unwrap_or("rejected")
        };
        let mut input = json!({"work_id":id,"control":key,"intent":intent,"outcome":told,
            "error":receipt["error"],"message":receipt["message"]});
        if intent == "respond" {
            let body: Value = serde_json::from_str(row.try_get("body")?)?;
            input["permission_id"] = body["permission_id"].clone();
        }
        mailbox::put(
            conn,
            &issuer,
            &exec,
            &format!("control:{key}"),
            "control",
            &input.to_string(),
            None,
        )
        .await?;
        signal(conn, &issuer, id, &format!("control:{key}")).await?;
    }
    effect(conn, id, key, &row, rule.effect, receipt).await
}
/// What a settled or refused control does to its record (`row`, as `settle` read it). A control
/// acts on the turn it was issued for; once that turn is over it moves nothing, but an answer still
/// closes its own request.
async fn effect(
    conn: &mut SqliteConnection,
    id: &str,
    key: &str,
    row: &SqliteRow,
    effect: Effect,
    receipt: &Value,
) -> Result<()> {
    let current: bool = row.try_get("current")?;
    let turn: String = row.try_get("turn")?;
    match effect {
        Effect::Request(answer_state) => {
            let body: Value = serde_json::from_str(row.try_get("body")?)?;
            let permission = body["permission_id"].as_str().unwrap_or_default();
            answer(conn, id, &turn, permission, answer_state, false).await?;
        }
        _ if !current => {}
        Effect::None => {}
        Effect::Running => {
            sqlx::query(
                "UPDATE work_delegations SET state='running' WHERE work=? AND state='dispatching'",
            )
            .bind(id)
            .execute(&mut *conn)
            .await?;
            bind(conn, id, receipt).await?;
        }
        Effect::Ended(outcome) => {
            bind(conn, id, receipt).await?;
            turn_over(conn, id, "receipt", key, outcome, receipt).await?;
        }
        Effect::LetGo(how) => let_go(conn, id, how).await?,
        Effect::NeverRan => {
            let undo: Option<String> = row.try_get("undo")?;
            if let Some(undo) = undo {
                // A resume the device refused never happened: the record is back as it was.
                if !live(conn, id).await? {
                    return let_go(conn, id, "cancelled").await;
                }
                let parent: Option<String> =
                    sqlx::query_scalar("SELECT parent FROM work_nodes WHERE id=?")
                        .bind(id)
                        .fetch_one(&mut *conn)
                        .await?;
                retire_questions(conn, id).await?;
                restore(conn, id, &serde_json::from_str(&undo)?).await?;
                return release_chain(conn, parent).await;
            }
            // A turn whose opening control never ran never started: it fails, and holds no session.
            let error = error_code(receipt).unwrap_or("control_refused").to_owned();
            let status: String = sqlx::query_scalar("SELECT status FROM work_nodes WHERE id=?")
                .bind(id)
                .fetch_one(&mut *conn)
                .await?;
            if CLOSED.contains(&status.as_str()) {
                let_go(conn, id, "failed").await?;
            } else {
                let end = json!({"key":format!("refused:{key}"),"outcome":"failed","summary":error,"reason":error});
                finish(conn, id, &end).await?;
            }
        }
    }
    Ok(())
}
/// Put a record back as a resume found it (`undo`, kept on the resume's prompt).
async fn restore(conn: &mut SqliteConnection, id: &str, undo: &Value) -> Result<()> {
    sqlx::query("UPDATE work_nodes SET parent=?,root=?,budget=?,status=?,summary=?,terminal_operation=?,updated=? WHERE id=?")
        .bind(undo["parent"].as_str())
        .bind(undo["root"].as_str())
        .bind(undo["budget"].as_str())
        .bind(undo["status"].as_str())
        .bind(undo["summary"].as_str())
        .bind(undo["terminal_operation"].as_str())
        .bind(undo["updated"].as_i64())
        .bind(id)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE work_delegations SET state=?,reason=?,turn=?,ended=? WHERE work=?")
        .bind(undo["state"].as_str())
        .bind(undo["reason"].as_str())
        .bind(undo["turn"].as_str())
        .bind(undo["ended"].as_str())
        .bind(id)
        .execute(&mut *conn)
        .await?;
    Ok(())
}

// Check the original actor, never a principal supplied by the model. Cleanup can
// outlive revocation but only for the specific native run originally admitted.
async fn shared_grant(
    conn: &mut SqliteConnection,
    exec: &str,
    device: &str,
    agent: &str,
    work: Option<&str>,
    cleanup: bool,
) -> Result<Option<String>> {
    Ok(sqlx::query_scalar("WITH RECURSIVE lineage(id) AS (
        SELECT ?1 UNION SELECT o.parent FROM lineage l JOIN executions x ON x.id=l.id
        JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL)
        SELECT g.id FROM lineage l JOIN executions x ON x.id=l.id AND x.source IS NOT NULL
        JOIN persons p ON p.id=x.original_actor AND p.enabled
        JOIN agent_share_status g ON g.grantee=coalesce(p.current_root,p.id)
        JOIN personal_devices d ON d.id=g.device AND d.revoked IS NULL
        JOIN device_origins o ON o.device_id=d.id
        JOIN persons provider ON provider.id=o.original_person AND provider.enabled
            AND coalesce(provider.current_root,provider.id)=g.provider
        WHERE g.device=?2 AND g.instance=?3 AND (g.state='active' OR ?5)
          AND (?4 IS NULL OR EXISTS(SELECT 1 FROM agent_share_runs a WHERE a.work=?4 AND a.grant_id=g.id))")
        .bind(exec).bind(device).bind(agent).bind(work).bind(cleanup).fetch_optional(conn).await?)
}

async fn authorized_device(
    conn: &mut SqliteConnection,
    row: &SqliteRow,
    exec: &str,
    device: &str,
    cleanup: bool,
) -> Result<bool> {
    let work: &str = row.try_get("work")?;
    let shared: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM agent_share_runs WHERE work=?)")
            .bind(work)
            .fetch_one(&mut *conn)
            .await?;
    if shared {
        return Ok(shared_grant(
            conn,
            exec,
            device,
            row.try_get("agent")?,
            Some(work),
            cleanup,
        )
        .await?
        .is_some());
    }
    Ok(matches!(
        crate::host::devices::owner(conn, exec, &json!({"device_id":device})).await?,
        crate::host::devices::Devices::Owned(_)
    ))
}

/// The Host's dispatch check for one pending control, at the transaction that hands it to the
/// plugin's pipe: whether it still goes out through `generation`, under the authority it is bound to.
enum Admission {
    Go,
    Wait,
    Refuse(&'static str),
    /// Nothing is left for it to act on: it settles without going out or telling anyone.
    Moot(&'static str),
}
async fn admission(
    conn: &mut SqliteConnection,
    row: &SqliteRow,
    generation: Option<&str>,
    read: bool,
) -> Result<Admission> {
    let plugin: String = row.try_get("plugin")?;
    let device: String = row.try_get("device")?;
    let intent: String = row.try_get("intent")?;
    let installed: Option<(String, Option<String>)> = sqlx::query_as(
        "SELECT revision,generation FROM host_installations WHERE plugin=? AND enabled",
    )
    .bind(&plugin)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((revision, running)) = installed else {
        return Ok(Admission::Refuse("plugin_unavailable"));
    };
    if revision != row.try_get::<String, _>("revision")? {
        return Ok(Admission::Refuse("plugin_revision_changed"));
    }
    let Some(generation) = generation.filter(|g| running.as_deref() == Some(*g)) else {
        return Ok(Admission::Wait);
    };
    if crate::host::domain::active(conn, &plugin, generation, "tool.call")
        .await
        .is_err()
    {
        return Ok(Admission::Refuse("plugin_grant_unavailable"));
    }
    let current: bool = row.try_get("current")?;
    let state: String = row.try_get("state")?;
    // A journal read asks about a control already written: what it was written under must still
    // hold, but not what it would need to go out now.
    if cleanup(&intent) {
        // A cancel or detach stops the turn it was issued for, on the device the record's own run
        // was given, whoever asked for it.
        if !read && (!current || LET_GO.contains(&state.as_str())) {
            return Ok(Admission::Moot("turn_over"));
        }
        let started: String = row.try_get("started")?;
        if !authorized_device(conn, row, &started, &device, true).await? {
            return Ok(Admission::Refuse("device_not_authorized"));
        }
    } else {
        if !read && !current {
            return Ok(Admission::Refuse("turn_ended"));
        }
        if !read && CLOSED.contains(&row.try_get::<String, _>("status")?.as_str()) {
            return Ok(Admission::Refuse("work_closed"));
        }
        if !read && intent == "respond" && !row.try_get::<bool, _>("answering")? {
            return Ok(Admission::Moot("request_resolved"));
        }
        let exec: String = row.try_get("execution")?;
        let deny = intent == "respond"
            && serde_json::from_str::<Value>(row.try_get("body")?)?["answer"] == "deny";
        if !authorized_device(conn, row, &exec, &device, deny).await? {
            return Ok(Admission::Refuse("device_not_authorized"));
        }
        if !read {
            if row.try_get::<bool, _>("withdrawn")? {
                return Ok(Admission::Refuse("source_withdrawn"));
            }
            let actor: String = sqlx::query_scalar(
                "SELECT coalesce(original_actor,origin) FROM executions WHERE id=?",
            )
            .bind(&exec)
            .fetch_one(&mut *conn)
            .await?;
            if crate::runtime::effects::authorize(conn, &exec, &actor, true)
                .await
                .is_err()
            {
                return Ok(Admission::Refuse("dispatch_denied"));
            }
        }
    }
    if !crate::host::personal::connector::live(conn, &plugin, &device).await? {
        return Ok(Admission::Wait);
    }
    Ok(Admission::Go)
}
/// Claim a pending control: {"params"} of the tool.call to write when the dispatch check lets it
/// go, now writing; {"refused"} when it refused it; {"settled"} when nothing is left for it to do;
/// null while it waits, or once it was decided elsewhere. With `read`, claim a journal read of an
/// unknown control instead: {"params"} of the get when the control's admission still holds;
/// otherwise null, and the control stays unknown, to be read again later.
async fn claim(
    conn: &mut SqliteConnection,
    key: &str,
    generation: Option<&str>,
    read: bool,
) -> Result<Value> {
    // A fork is asked for until a prompt of the record may have created its session: only one the
    // device definitely refused did not.
    let row = sqlx::query("SELECT c.work,c.execution,c.revision,c.intent,c.body,c.reads,d.plugin,d.device,d.agent,d.session,d.fork_from,d.cwd,
        d.relationship,d.scope,d.notify_turn_end,d.state,w.status,c.turn=d.turn AS current,
        (SELECT t.execution FROM work_native_controls t WHERE t.key=c.turn) AS started,
        EXISTS(SELECT 1 FROM work_delegation_requests r WHERE r.work=c.work AND r.turn=c.turn
         AND r.permission=json_extract(c.body,'$.permission_id') AND r.answer_state='answering') AS answering,
        EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=c.event) AS withdrawn,
        c.intent='prompt' AND d.session IS NULL AND NOT EXISTS(SELECT 1 FROM work_native_controls p
         WHERE p.work=c.work AND p.intent='prompt' AND p.rowid<c.rowid AND p.state!='refused') AS forks
        FROM work_native_controls c JOIN work_delegations d ON d.work=c.work JOIN work_nodes w ON w.id=c.work
        WHERE c.key=? AND c.state=?")
        .bind(key).bind(if read { "unknown" } else { "pending" }).fetch_optional(&mut *conn).await?;
    let Some(row) = row else {
        return Ok(Value::Null);
    };
    let work: String = row.try_get("work")?;
    if read {
        let reads: i64 = row.try_get("reads")?;
        let args = json!({"intent":"get","operation_id":key,"delegation":work,"device_id":row.try_get::<String,_>("device")?});
        let params = match admission(conn, &row, generation, true).await? {
            Admission::Wait => {
                // Waiting for a live pipe consumed no journal attempt.
                sqlx::query("UPDATE work_native_controls SET read_at=? WHERE key=?")
                    .bind(tree::tick()?)
                    .bind(key)
                    .execute(&mut *conn)
                    .await?;
                return Ok(Value::Null);
            }
            Admission::Go => Some(frame(&row, &format!("get:{key}:{reads}"), args)?),
            _ => None,
        };
        if let Some(params) = params
            && within(conn, &row, &params).await?
        {
            return Ok(json!({"params":params}));
        }
        sqlx::query("UPDATE work_native_controls SET reads=reads+1,read_at=? WHERE key=?")
            .bind(tree::tick()?)
            .bind(key)
            .execute(&mut *conn)
            .await?;
        return Ok(Value::Null);
    }
    // One control of a record is on the wire at a time, in the order issued.
    let ahead: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM work_native_controls WHERE work=?1 AND (state='writing'
        OR (state='pending' AND rowid<(SELECT rowid FROM work_native_controls WHERE key=?2))))",
    )
    .bind(&work)
    .bind(key)
    .fetch_one(&mut *conn)
    .await?;
    if ahead {
        return Ok(Value::Null);
    }
    let error = match admission(conn, &row, generation, false).await? {
        Admission::Wait => return Ok(Value::Null),
        Admission::Moot(why) => {
            sqlx::query("UPDATE work_native_controls SET state='refused',receipt=? WHERE key=?")
                .bind(json!({"outcome":"moot","reason":why}).to_string())
                .bind(key)
                .execute(&mut *conn)
                .await?;
            return Ok(json!({"settled":why}));
        }
        Admission::Refuse(error) => error,
        Admission::Go => match params(&row, key) {
            Ok(params) if within(conn, &row, &params).await? => {
                sqlx::query("UPDATE work_native_controls SET state='writing',attempts=attempts+1 WHERE key=?")
                    .bind(key)
                    .execute(&mut *conn)
                    .await?;
                return Ok(json!({"params":params}));
            }
            Ok(_) => "control_outside_manifest",
            Err(_) => "invalid_control",
        },
    };
    settle(
        conn,
        &work,
        key,
        &json!({"outcome":"refused","error":error}),
        Said::Refused,
    )
    .await?;
    Ok(json!({"refused":error}))
}
/// Whether the agent_control tool frozen for the execution a control answers to (the run its turn
/// was started with, for a cancel or detach) takes `params`, as the Host's gate checks any
/// tool.call: the same plugin and revision, and arguments its schema accepts.
async fn within(conn: &mut SqliteConnection, row: &SqliteRow, params: &Value) -> Result<bool> {
    let intent: String = row.try_get("intent")?;
    let exec: String = row.try_get(if cleanup(&intent) {
        "started"
    } else {
        "execution"
    })?;
    let Some(tool) = frozen_control(conn, &exec).await? else {
        return Ok(false);
    };
    let plugin: String = row.try_get("plugin")?;
    Ok(tool
        .provider
        .as_ref()
        .is_some_and(|p| p.id == plugin && params["revision"] == p.revision)
        && jsonschema::validator_for(&tool.schema)?.is_valid(&params["arguments"]))
}
/// The tool.call that writes a claimed control out. Its handle comes from the control's key, so the
/// call is the same call whichever process makes it.
fn params(row: &SqliteRow, key: &str) -> Result<Value> {
    let work: String = row.try_get("work")?;
    let fork_from: Option<String> = row
        .try_get::<Option<String>, _>("fork_from")?
        .filter(|_| row.try_get::<bool, _>("forks").unwrap_or(false));
    let scope: Option<String> = row.try_get("scope")?;
    let mut args = json!({"key":key,"intent":row.try_get::<String,_>("intent")?,"delegation":work,
        "device_id":row.try_get::<String,_>("device")?,"agent":row.try_get::<String,_>("agent")?,
        "session":row.try_get::<Option<String>,_>("session")?,"cwd":row.try_get::<Option<String>,_>("cwd")?,
        "relationship":row.try_get::<String,_>("relationship")?,"scope":scope.as_deref().map(serde_json::from_str::<Value>).transpose()?,
        "notify_turn_end":row.try_get::<bool,_>("notify_turn_end")?,"fork":fork_from.is_some()});
    if let Some(from) = fork_from {
        args["fork_from"] = json!(from);
    }
    if let Value::Object(body) = serde_json::from_str::<Value>(row.try_get("body")?)? {
        for (k, v) in body {
            args[k] = v;
        }
    }
    frame(row, key, args)
}
/// The agent_control tool.call `operation`, under the revision the control is bound to.
fn frame(row: &SqliteRow, operation: &str, args: Value) -> Result<Value> {
    let handle = format!("{:x}", Sha256::digest(operation.as_bytes()));
    let params = json!({"handle":&handle[..32],"operation":operation,"parent":null,"ordinal":null,
        "revision":row.try_get::<String,_>("revision")?,"name":crate::tools::contract::AGENT_CONTROL,"arguments":args});
    crate::host::grants::schema("tool.call", "host_to_plugin", &params)?;
    // The frame must fit the pipe, or the session would end with the control half written.
    if params.to_string().len() + 256 > yuki_plugin_sdk::MAX_FRAME_BYTES {
        return Err("control frame too large".into());
    }
    Ok(params)
}
pub async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::Claim {
            key,
            generation,
            read,
        } => claim(conn, key, generation.as_deref(), *read).await,
        Change::Sent(key) => {
            sqlx::query(
                "UPDATE work_native_controls SET state='sent' WHERE key=? AND state='writing'",
            )
            .bind(key)
            .execute(conn)
            .await?;
            Ok(Value::Null)
        }
        Change::Lost(key) => {
            sqlx::query(
                "UPDATE work_native_controls SET state='unknown' WHERE key=? AND state='writing'",
            )
            .bind(key)
            .execute(conn)
            .await?;
            Ok(Value::Null)
        }
        Change::Refused(key, reply) => {
            let work: Option<String> = sqlx::query_scalar(
                "SELECT work FROM work_native_controls WHERE key=? AND state='writing'",
            )
            .bind(key)
            .fetch_optional(&mut *conn)
            .await?;
            if let Some(work) = work {
                // The plugin may relay the device's own answer as its refusal (a request already
                // resolved, an operation the device does not hold): the table reads it as that.
                let receipt =
                    json!({"outcome":"refused","error":reply["error"],"message":reply["message"]});
                settle(conn, &work, key, &receipt, said(&receipt)).await?;
            }
            Ok(Value::Null)
        }
        Change::Read { key, reply } => read(conn, key, reply.as_ref()).await,
    }
}
/// At writer start: a control an earlier process left writing may or may not have reached the
/// device. It is unknown, read from the journal like any other, and holds back nothing.
pub async fn recover(conn: &mut SqliteConnection) -> Result<()> {
    sqlx::query("UPDATE work_native_controls SET state='unknown' WHERE state='writing'")
        .execute(conn)
        .await?;
    Ok(())
}
/// What the device journal said of a control whose outcome is unknown (EXT-012's get: the receipt
/// folded under the control's own key, or not_found), read as any receipt is. No answer, a refused
/// read, or a status the table reads as unknown leaves it unknown, to be read again later. Absence
/// never makes it failed, and never sends it again.
async fn read(conn: &mut SqliteConnection, key: &str, reply: Option<&Value>) -> Result<Value> {
    let row: Option<(String, String)> = sqlx::query_as(
        "SELECT work,intent FROM work_native_controls WHERE key=? AND state='unknown'",
    )
    .bind(key)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((work, intent)) = row else {
        return Ok(Value::Null);
    };
    let stored = reply.filter(|r| r["ok"] == true).map(|r| &r["data"]);
    match stored.map(|d| (d, said(d))) {
        Some((receipt, said)) if rule(&intent, said).state != "unknown" => {
            settle(conn, &work, key, receipt, said).await?
        }
        _ => {
            sqlx::query("UPDATE work_native_controls SET reads=reads+1,read_at=? WHERE key=?")
                .bind(tree::tick()?)
                .bind(key)
                .execute(&mut *conn)
                .await?;
        }
    }
    Ok(Value::Null)
}

/// Records with a control on the wire in this process. One control per record is in flight, in
/// the order issued.
static SENDING: LazyLock<Mutex<HashSet<String>>> = LazyLock::new(Default::default);
/// Controls whose journal this process is reading now.
static READING: LazyLock<Mutex<HashSet<String>>> = LazyLock::new(Default::default);
/// How long an unknown control waits before its journal is read again: doubling from a second, at
/// most five minutes.
fn due(reads: i64, read_at: Option<i64>, now: i64) -> bool {
    read_at.is_none_or(|at| now >= at + (1000_i64 << (reads - 1).clamp(0, 8)).min(300_000))
}

/// Write controls out to their connectors, outside every writer (#637), and read the journal of
/// those whose outcome is unknown.
pub fn kick(store: &Store) {
    let store = store.clone();
    tokio::spawn(async move {
        if let Err(error) = flush(&store).await {
            eprintln!("native control write-out: {error}");
        }
    });
}
async fn flush(store: &Store) -> Result<()> {
    let Some(host) = store.host.clone() else {
        return Ok(());
    };
    // Each record's next pending control, unless one of its controls is being written; and every
    // control whose outcome is not known. An unknown control holds back no later one.
    let rows = sqlx::query("SELECT c.key,c.state,c.work,c.execution,c.revision,c.reads,c.read_at,d.plugin,d.device,
        (SELECT revision FROM host_installations WHERE plugin=d.plugin AND enabled) AS installed
        FROM work_native_controls c JOIN work_delegations d ON d.work=c.work
        WHERE c.state='unknown' OR (c.state='pending' AND NOT EXISTS(SELECT 1 FROM work_native_controls p
         WHERE p.work=c.work AND (p.state='writing' OR (p.state='pending' AND p.rowid<c.rowid))))
        ORDER BY c.rowid")
        .fetch_all(store.readers()).await?;
    let now = tree::tick()?;
    for row in rows {
        let work: String = row.try_get("work")?;
        let key: String = row.try_get("key")?;
        let plugin: String = row.try_get("plugin")?;
        let device: String = row.try_get("device")?;
        let state: String = row.try_get("state")?;
        let installed: Option<String> = row.try_get("installed")?;
        let generation = host.generation(&plugin).await;
        if state == "unknown" {
            // Its journal is read through the plugin's pipe, whose writer admits the read as it
            // would the control.
            let reads: i64 = row.try_get("reads")?;
            if !due(reads, row.try_get("read_at")?, now) {
                continue;
            }
            let Some(generation) = generation else {
                continue;
            };
            if !READING.lock().unwrap().insert(key.clone()) {
                continue;
            }
            // The row was read before the slots were checked: a read that finished in between
            // counted itself. Reading it again would ask about a control already answered.
            let current: Option<(String, i64)> =
                sqlx::query_as("SELECT state,reads FROM work_native_controls WHERE key=?")
                    .bind(&key)
                    .fetch_optional(store.readers())
                    .await
                    .unwrap_or(None);
            if current != Some((state, reads)) {
                READING.lock().unwrap().remove(&key);
                continue;
            }
            let (store, host) = (store.clone(), host.clone());
            tokio::spawn(async move {
                let reply = host
                    .agent_control(&store, &plugin, &generation, &key, true)
                    .await
                    .ok();
                // A read the writer did not admit was counted there.
                if reply.as_ref().is_none_or(|r| r.get("claimed").is_none()) {
                    let _ = store
                        .write(Mutation::Delegation(Change::Read {
                            key: key.clone(),
                            reply,
                        }))
                        .await;
                }
                READING.lock().unwrap().remove(&key);
            });
            continue;
        }
        let Some(generation) = generation else {
            // The plugin is not running: the control waits for it, unless the plugin that may
            // carry it is gone; then the writer refuses it.
            if installed != Some(row.try_get::<String, _>("revision")?) {
                let _ = store
                    .write(Mutation::Delegation(Change::Claim {
                        key,
                        generation: None,
                        read: false,
                    }))
                    .await;
            }
            continue;
        };
        // A device still the requester's waits for its connection; any other goes to the writer,
        // which refuses it.
        let mut db = store.readers().acquire().await?;
        let exec: String = row.try_get("execution")?;
        let owned = matches!(
            crate::host::devices::owner(&mut db, &exec, &json!({"device_id":device})).await?,
            crate::host::devices::Devices::Owned(_)
        );
        if owned && !crate::host::personal::connector::live(&mut db, &plugin, &device).await? {
            continue;
        }
        drop(db);
        if !SENDING.lock().unwrap().insert(work.clone()) {
            continue;
        }
        let (store, host) = (store.clone(), host.clone());
        tokio::spawn(async move {
            let next = write(&store, &host, &plugin, &generation, &key).await;
            SENDING.lock().unwrap().remove(&work);
            // The record's next control may go now.
            if next {
                kick(&store);
            }
        });
    }
    Ok(())
}
/// Hand a pending control to the plugin's pipe, where the writer claims it at dequeue, and record
/// the plugin's answer. Whether the record's next control may go.
async fn write(
    store: &Store,
    host: &crate::host::Hub,
    plugin: &str,
    generation: &str,
    key: &str,
) -> bool {
    let reply = host
        .agent_control(store, plugin, generation, key, false)
        .await;
    // The plugin's business answer says whether it took the control; no answer leaves its outcome
    // unknown.
    let change = match reply {
        // The writer did not let it out: refused or settled, the next may go; waiting, it may not.
        Ok(reply) if reply.get("claimed").is_some() => return !reply["claimed"].is_null(),
        Ok(reply) if reply["ok"] == true => Change::Sent(key.into()),
        Ok(reply) if reply["ok"] == false => Change::Refused(key.into(), reply),
        _ => Change::Lost(key.into()),
    };
    store.write(Mutation::Delegation(change)).await.is_ok()
}

#[cfg(test)]
pub(crate) mod tests {
    use sqlx::Connection;

    /// The store invariants (invariants.sql) a store breaks: CORE-064's case runs the same file at every checkpoint.
    pub(crate) async fn broken(db: &mut sqlx::SqliteConnection) -> Vec<(String, String)> {
        sqlx::query_as(include_str!("invariants.sql"))
            .fetch_all(db)
            .await
            .unwrap()
    }

    /// Each state the CORE-064 land review found the facts left in, when they came in an order a handler did not
    /// expect, breaks the invariant that names it; the state the same facts converge to keeps them all. (B3, a
    /// question the parent is never asked again, is a wake the store cannot show: its case scenario holds it.)
    #[tokio::test]
    async fn the_store_invariants_name_each_order_the_land_review_found() {
        // Root B and its delegation record D, whose first prompt t the device took, on session native-1. A is a
        // Work that finished earlier.
        const BASE: &str = "INSERT INTO work_nodes VALUES('A','A',NULL,'completed',NULL),('B','B',NULL,'active',NULL),
            ('D','B','B','active',NULL);
            INSERT INTO executions(id,state) VALUES('xb','completed');
            INSERT INTO work_delegations(work,plugin,device,agent,session,relationship,scope,notify_turn_end,turn,state,created)
             VALUES('D','p','dev','claude','native-1','delegate','{}',1,'t','running',0);
            INSERT INTO work_native_controls(key,work,issuer,execution,turn,revision,intent,body,state,attempts,created)
             VALUES('t','D','B','xb','t','r','prompt','{}','settled',1,0);";
        let cases = [
            // B1: B resumed D and finished; the device refused the resume after, and D went back to A.
            (
                "finished_work_left_active",
                "B",
                "UPDATE work_nodes SET parent='A',root='A',status='completed' WHERE id='D';
                UPDATE work_delegations SET state='completed' WHERE work='D';
                INSERT INTO work_deferred_completions VALUES('B','xb','finish','done');",
                "UPDATE work_nodes SET status='completed' WHERE id='B'; DELETE FROM work_deferred_completions;",
            ),
            // B2: D was cancelled while its resume t2 waited; the device then refused t2, and its undo ran.
            (
                "undo_replaced_terminal",
                "D",
                "INSERT INTO work_native_controls(key,work,issuer,execution,turn,revision,intent,body,state,attempts,created,undo)
                 VALUES('t2','D','B','xb','t2','r','prompt','{}','refused',1,1,'{\"status\":\"completed\",\"terminal_operation\":\"end\"}'),
                 ('k','D','B','xb','t2','r','cancel','{}','refused',0,2,NULL);
                UPDATE work_nodes SET status='completed',terminal_operation='end' WHERE id='D';
                UPDATE work_delegations SET state='completed' WHERE work='D';",
                "UPDATE work_nodes SET status='cancelled',terminal_operation='k' WHERE id='D';",
            ),
            // B4: the native terminal resolved permission 7 of turn t before its request came; the request opened it.
            (
                "resolved_request_reopened",
                "D",
                "INSERT INTO work_protocol_objects VALUES('r','{\"kind\":\"progress\",\"control\":\"t\",\"native_method\":\"serverRequest/resolved\",\"native\":{\"requestId\":7}}',1,0);
                INSERT INTO work_delegation_events VALUES('D','resolved-1','progress','r','f',0,1,NULL);
                INSERT INTO work_delegation_requests(work,turn,permission,kind,answer_at,received,answer_state)
                 VALUES('D','t','7','permission','yuki_or_user',1,'open');
                UPDATE work_delegations SET state='waiting_parent' WHERE work='D';",
                "UPDATE work_delegation_requests SET answer_state='resolved';
                UPDATE work_delegations SET state='running' WHERE work='D';",
            ),
            // B5: D asked permission 7, then its turn failed.
            (
                "ended_record_asks",
                "D",
                "INSERT INTO work_delegation_requests(work,turn,permission,kind,answer_at,received,answer_state)
                 VALUES('D','t','7','permission','yuki_or_user',1,'open');
                UPDATE work_nodes SET status='failed' WHERE id='D';
                UPDATE work_delegations SET state='failed' WHERE work='D';",
                "UPDATE work_delegation_requests SET answer_state='resolved';",
            ),
            // B6: D forked; its first prompt's outcome is unknown, so its session may exist, and a resume t2 went out.
            (
                "session_continued_unknown",
                "D",
                "UPDATE work_native_controls SET state='unknown' WHERE key='t';
                INSERT INTO work_native_controls(key,work,issuer,execution,turn,revision,intent,body,state,attempts,created)
                 VALUES('t2','D','B','xb','t2','r','prompt','{}','unknown',1,1);
                UPDATE work_delegations SET session=NULL,turn='t2' WHERE work='D';",
                "UPDATE work_delegations SET session='native-fork' WHERE work='D';",
            ),
            // B7: D's last question was answered; it still reads as waiting on its parent.
            (
                "waiting_parent_mismatch",
                "D",
                "INSERT INTO work_delegation_requests(work,turn,permission,kind,answer_at,received,answer_state)
                 VALUES('D','t','p1','permission','yuki_or_user',1,'answered');
                UPDATE work_delegations SET state='waiting_parent' WHERE work='D';",
                "UPDATE work_delegations SET state='running' WHERE work='D';",
            ),
        ];
        for (invariant, work, order, converged) in cases {
            let mut db = sqlx::SqliteConnection::connect("sqlite::memory:")
                .await
                .unwrap();
            sqlx::raw_sql(
                "CREATE TABLE work_nodes(id TEXT PRIMARY KEY,root TEXT,parent TEXT,status TEXT,terminal_operation TEXT);
                CREATE TABLE events(id INTEGER PRIMARY KEY);
                CREATE TABLE work_accept_sources(event INTEGER,work TEXT);
                CREATE TABLE invalidated_sources(source INTEGER PRIMARY KEY);
                CREATE TABLE executions(id TEXT PRIMARY KEY,state TEXT,cancelled INTEGER DEFAULT 0);
                CREATE TABLE work_suspensions(work TEXT PRIMARY KEY,reason TEXT);
                CREATE TABLE work_runs(execution TEXT PRIMARY KEY,work TEXT,occurrence TEXT,kind TEXT);",
            )
            .execute(&mut db)
            .await
            .unwrap();
            sqlx::raw_sql(include_str!("../../migrations/0073_work_continuity.sql"))
                .execute(&mut db)
                .await
                .unwrap();
            sqlx::raw_sql(include_str!("../../migrations/0222_held_work.sql"))
                .execute(&mut db)
                .await
                .unwrap();
            sqlx::raw_sql(BASE).execute(&mut db).await.unwrap();
            let found = broken(&mut db).await;
            assert!(found.is_empty(), "the base state breaks {found:?}");
            sqlx::raw_sql(order).execute(&mut db).await.unwrap();
            assert_eq!(
                broken(&mut db).await,
                [(invariant.to_owned(), work.to_owned())],
                "{invariant}"
            );
            sqlx::raw_sql(converged).execute(&mut db).await.unwrap();
            let found = broken(&mut db).await;
            assert!(
                found.is_empty(),
                "{invariant} converged, yet breaks {found:?}"
            );
        }
    }

    /// B10: whether a timeline ref stays depends on whether its owner can still be resumed, never
    /// on which of a record and its root closed first; a paid reader's ref always stays.
    #[tokio::test]
    async fn closing_order_never_decides_which_refs_stay() {
        let mut survivors = Vec::new();
        for root_first in [true, false] {
            let mut db = sqlx::SqliteConnection::connect("sqlite::memory:")
                .await
                .unwrap();
            sqlx::raw_sql(
                "CREATE TABLE work_nodes(id TEXT PRIMARY KEY,root TEXT,parent TEXT,status TEXT);
                CREATE TABLE events(id INTEGER PRIMARY KEY);
                CREATE TABLE work_accept_sources(event INTEGER,work TEXT);
                CREATE TABLE invalidated_sources(source INTEGER PRIMARY KEY);",
            )
            .execute(&mut db)
            .await
            .unwrap();
            sqlx::raw_sql(include_str!("../../migrations/0073_work_continuity.sql"))
                .execute(&mut db)
                .await
                .unwrap();
            // Root r; its delegation record d, which a later Work may resume; its own child c, which none can.
            sqlx::raw_sql("INSERT INTO work_nodes VALUES('r','r',NULL,'active'),('d','r','r','active'),('c','r','r','active')")
                .execute(&mut db)
                .await
                .unwrap();
            sqlx::raw_sql("INSERT INTO work_delegations(work,plugin,device,agent,relationship,scope,notify_turn_end,state,created)
                VALUES('d','p','dev','claude','delegate','{}',1,'running',0)")
                .execute(&mut db)
                .await
                .unwrap();
            sqlx::raw_sql("INSERT INTO work_protocol_objects VALUES('D','{}',2,0),('C','{}',2,0),('R','{}',2,0),('P','{}',2,0),('L','{}',2,0);
                INSERT INTO work_protocol_refs VALUES('D','d','work'),('C','c','work'),('R','r','work'),('P','d','work'),('P','paid','reader');")
                .execute(&mut db)
                .await
                .unwrap();
            let (first, then) = if root_first {
                ("('r')", "('d','c')")
            } else {
                ("('d','c')", "('r')")
            };
            for ids in [first, then] {
                sqlx::raw_sql(&format!(
                    "UPDATE work_nodes SET status='completed' WHERE id IN{ids}"
                ))
                .execute(&mut db)
                .await
                .unwrap();
            }
            // A late event after the record closed.
            sqlx::raw_sql("INSERT INTO work_protocol_refs VALUES('L','d','work');
                DELETE FROM work_protocol_objects WHERE digest NOT IN(SELECT object FROM work_protocol_refs)")
                .execute(&mut db)
                .await
                .unwrap();
            let kept: Vec<String> =
                sqlx::query_scalar("SELECT digest FROM work_protocol_objects ORDER BY digest")
                    .fetch_all(&mut db)
                    .await
                    .unwrap();
            survivors.push(kept);
        }
        assert_eq!(
            survivors[0], survivors[1],
            "the closing order decided which objects stayed"
        );
        assert_eq!(survivors[0], ["D", "P"]);
    }
}
