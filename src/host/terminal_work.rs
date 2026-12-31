//! The record of every command the Host sends, in Yuki's environment or on a person's computer. It is
//! written before the command leaves, bound to its original request and its Work, or to the original
//! execution of a turn that has none, never to model arguments. What waits for a command, closes it or
//! tells its outcome reads this record (migration 0125 names its stages).
use super::{calls::Request, domain, personal::devices_api};
use crate::{Result, privacy::source, runtime::effects, tools::contract::Refusal};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::{
    collections::HashSet,
    sync::{LazyLock, Mutex},
};

/// The commands this process itself is handing over now. Nothing outlives the process that could still
/// send one, so this is no part of the record: after a restart none is being handed over.
static CARRIED: LazyLock<Mutex<HashSet<String>>> = LazyLock::new(Default::default);
/// Held from before a call may leave until its answer is stored, or until the turn drops it.
pub(crate) struct Carrying(String);
impl Carrying {
    pub(crate) fn begin(handle: &str) -> Self {
        CARRIED.lock().unwrap().insert(handle.into());
        Self(handle.into())
    }
}
impl Drop for Carrying {
    fn drop(&mut self) {
        CARRIED.lock().unwrap().remove(&self.0);
    }
}
/// Whether this process may still send the command: looking for it in vain says nothing yet.
pub(super) fn carried(handle: &str) -> bool {
    CARRIED.lock().unwrap().contains(handle)
}

fn terminal(tool: &str) -> bool {
    matches!(tool, "terminal_exec" | "terminal_read" | "terminal_control")
}

async fn work(db: &mut SqliteConnection, exec: &str) -> Result<String> {
    let (work,actor):(String,String)=sqlx::query_as("SELECT w.id,coalesce(x.original_actor,x.origin) FROM executions x JOIN work_runs r ON r.execution=x.id AND r.work=x.work_id JOIN work_nodes w ON w.id=r.work JOIN executions owner ON owner.id=w.owner_execution WHERE x.id=? AND w.status IN('active','need_input') AND w.goal IS NOT NULL AND NOT EXISTS(SELECT 1 FROM work_suspensions WHERE work=w.id) AND NOT EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event WHERE s.work=w.id) AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=owner.source OR i.source IN(SELECT event FROM main_dependencies WHERE execution=owner.id))").bind(exec).fetch_optional(&mut *db).await?.ok_or("active original Work required")?;
    effects::authorize(db, exec, &actor, true).await?;
    Ok(work)
}
async fn actor(db: &mut SqliteConnection, exec: &str) -> Result<String> {
    Ok(
        sqlx::query_scalar("SELECT coalesce(original_actor,origin) FROM executions WHERE id=?")
            .bind(exec)
            .fetch_one(db)
            .await?,
    )
}
/// The Work an execution runs in now. None for a turn without one, whose own source and route must hold.
async fn place(db: &mut SqliteConnection, exec: &str) -> Result<Option<String>> {
    let bound: bool = sqlx::query_scalar("SELECT x.work_id IS NOT NULL OR EXISTS(SELECT 1 FROM work_runs WHERE execution=x.id) FROM executions x WHERE x.id=?")
        .bind(exec)
        .fetch_one(&mut *db)
        .await?;
    if bound {
        return Ok(Some(work(db, exec).await?));
    }
    let actor = actor(db, exec).await?;
    effects::authorize(db, exec, &actor, true).await?;
    Ok(None)
}
/// A call opened in a Work stays in it. A turn that had none may start one after the call left.
async fn stays(db: &mut SqliteConnection, exec: &str, bound: Option<&str>) -> Result<()> {
    if let Some(bound) = bound {
        if work(db, exec).await? != bound {
            return Err("terminal Work changed".into());
        }
    } else {
        let actor = actor(db, exec).await?;
        effects::authorize(db, exec, &actor, true).await?;
    }
    Ok(())
}
/// Whose turn it is: the person it acts for, or else its registered origin.
async fn requester(db: &mut SqliteConnection, exec: &str) -> Result<String> {
    if let Some(person) = crate::runtime::acting::person(db, exec).await? {
        return Ok(person.root);
    }
    Ok(sqlx::query_scalar("WITH RECURSIVE lineage(id,n) AS(SELECT ?1,0 UNION ALL SELECT o.parent,l.n+1 FROM lineage l JOIN executions x ON x.id=l.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL)
        SELECT coalesce(root.id,x.original_actor,x.origin) FROM lineage l JOIN executions x ON x.id=l.id LEFT JOIN persons p ON p.id=x.original_actor LEFT JOIN persons root ON root.id=coalesce(p.current_root,p.id) ORDER BY l.n DESC LIMIT 1")
        .bind(exec)
        .fetch_one(db)
        .await?)
}
async fn erased(db: &mut SqliteConnection, exec: &str) -> Result<bool> {
    let event: Option<i64> = sqlx::query_scalar("SELECT source FROM executions WHERE id=?")
        .bind(exec)
        .fetch_one(&mut *db)
        .await?;
    source::execution_erased(db, exec, event).await
}
/// Whether a source of this command is gone: one of the turn it was sent in, or one of its Work. Asked by
/// everything that shows, reads, controls or ends a command.
pub(crate) async fn forgotten(
    db: &mut SqliteConnection,
    exec: &str,
    work: Option<&str>,
) -> Result<bool> {
    if erased(db, exec).await? {
        return Ok(true);
    }
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event WHERE s.work=?)")
        .bind(work)
        .fetch_one(db)
        .await?)
}
/// Whether a call of `exec` may read or control the run `origin` launched. Upstream asks nobody. Here a Work
/// reaches the runs of its own tree, a person their own runs from any turn or Work, and anybody may read,
/// not control, a run of the conversation they are in.
async fn reaches(
    db: &mut SqliteConnection,
    exec: &str,
    place: Option<&str>,
    origin: &str,
    launched: Option<&str>,
    read: bool,
) -> Result<bool> {
    if let Some(place) = place.filter(|place| launched == Some(*place)) {
        return Ok(work(db, origin).await? == place);
    }
    if forgotten(db, origin, launched).await? {
        return Ok(false);
    }
    if let (Some(place), Some(launched)) = (place, launched)
        && within(db, place, launched).await?
    {
        return Ok(true);
    }
    Ok(requester(db, exec).await? == requester(db, origin).await?
        || read && together(db, exec, origin).await?)
}
/// Two turns of one conversation: what one of them showed there, the other may look at.
async fn together(db: &mut SqliteConnection, exec: &str, origin: &str) -> Result<bool> {
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM main_turns a JOIN main_turns b ON b.conversation=a.conversation WHERE a.execution=?1 AND b.execution=?2)")
        .bind(exec)
        .bind(origin)
        .fetch_one(db)
        .await?)
}
async fn within(db: &mut SqliteConnection, root: &str, work: &str) -> Result<bool> {
    Ok(sqlx::query_scalar("WITH RECURSIVE tree(id) AS(SELECT ?1 UNION SELECT w.id FROM work_nodes w JOIN tree t ON w.parent=t.id) SELECT EXISTS(SELECT 1 FROM tree WHERE id=?2)")
        .bind(root)
        .bind(work)
        .fetch_one(db)
        .await?)
}
/// What becomes of the command when its Work finishes (upstream _initial_progress).
fn finish(args: &Value) -> &str {
    args["on_finish"]
        .as_str()
        .unwrap_or(if args["tty"] == true { "keep" } else { "wait" })
}

pub(super) async fn open(
    db: &mut SqliteConnection,
    r: &Request,
    h: &str,
    generation: &str,
) -> Result<()> {
    if !terminal(&r.name) {
        return Ok(());
    }
    if ["work_id", "execution", "env", "request_id", "manager"]
        .iter()
        .any(|k| r.args.get(k).is_some())
    {
        return Err("server terminal scope is supplied by the Host".into());
    }
    let device = match r.args.get("device_id") {
        Some(device) => Some(device.as_str().ok_or("device_id must be a string")?),
        None => None,
    };
    // The plugin carries it over a connection of its own, where the Host can neither follow nor stop it.
    let mut relayed = false;
    if let Some(device) = device {
        // The device's owner is checked at dispatch.
        if !crate::host::personal::device_link::linked(db, device).await? {
            if r.name != "terminal_exec"
                || !crate::host::personal::connector::live(db, &r.plugin, device).await?
            {
                return Err("no open connection to this computer".into());
            }
            if r.args.get("on_finish").is_some_and(|v| !v.is_null()) {
                return Err(Refusal::new(
                    "on_finish_not_supported",
                    "这台电脑由插件自己连接，这里不能随任务等待、保留或关闭它的命令，本次没有执行；省略 on_finish",
                )
                .into());
            }
            relayed = true;
        }
    } else {
        domain::active(db, &r.plugin, generation, "terminal.work").await?;
    }
    let w = place(db, &r.execution).await?;
    let finish =
        (r.name == "terminal_exec").then(|| if relayed { "keep" } else { finish(&r.args) });
    if finish == Some("close") && w.is_none() {
        return Err(Refusal::new(
            "close_on_finish_requires_work",
            "on_finish=close 只随所属任务关闭命令，这里没有任务，本次没有执行",
        )
        .into());
    }
    let deployment = sqlx::query_scalar::<_, Option<String>>(
        "SELECT json_extract(value,'$.deployment') FROM core_meta WHERE key='plugin-approval:'||?",
    )
    .bind(&r.plugin)
    .fetch_optional(&mut *db)
    .await?
    .flatten();
    // On a computer the Host itself runs the command, whatever the plugin's deployment says.
    let deployment = match deployment {
        None if device.is_some() => String::new(),
        found => found.ok_or("plugin deployment is not approved")?,
    };
    let launch: Option<String> = if r.name == "terminal_exec" {
        None
    } else {
        let run = r.args["run_id"]
            .as_str()
            .ok_or("an observed Manager run is required")?;
        let found: Option<(String, String, Option<String>)> = sqlx::query_as("SELECT t.handle,c.execution,t.work FROM terminal_work_calls t JOIN host_calls c USING(handle) WHERE t.plugin=? AND t.deployment=? AND t.run=?")
            .bind(&r.plugin)
            .bind(&deployment)
            .bind(run)
            .fetch_optional(&mut *db)
            .await?;
        // Someone else's run is answered as one that does not exist, and so is a forgotten one.
        let unknown = || Refusal::new("run_not_found", "没有这个命令 id；用 run_command 返回的 id");
        if found.is_none() && device.is_some() {
            let sent: Option<(String, Option<String>)> = sqlx::query_as("SELECT c.execution,t.work FROM terminal_work_calls t JOIN host_calls c USING(handle) WHERE t.handle=?1 AND t.device IS NOT NULL
                UNION ALL SELECT o.execution,x.work_id FROM agent_runs o JOIN executions x ON x.id=o.execution WHERE o.run=?1 LIMIT 1")
                .bind(run)
                .fetch_optional(&mut *db)
                .await?;
            if let Some((exec, work)) = sent
                && forgotten(db, &exec, work.as_deref()).await?
            {
                return Err(unknown().into());
            }
            // Started before computers had records: its owner's device check is all there is.
            return Ok(());
        }
        let (handle, origin, launched) = found.ok_or_else(unknown)?;
        let read = r.name == "terminal_read";
        if !reaches(
            db,
            &r.execution,
            w.as_deref(),
            &origin,
            launched.as_deref(),
            read,
        )
        .await?
        {
            return Err(unknown().into());
        }
        if origin != r.execution && (launched.is_none() || launched != w) {
            // This turn learns what the launching one wrote, and forgets it with it.
            sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,id FROM events WHERE id IN(SELECT source FROM executions WHERE id=?2 UNION SELECT event FROM main_dependencies WHERE execution=?2) AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=events.id)")
                .bind(&r.execution)
                .bind(&origin)
                .execute(&mut *db)
                .await?;
        }
        Some(handle)
    };
    // Only a call proven unsent comes here twice: on the exact frozen scope, and its way is decided anew.
    sqlx::query_scalar::<_,String>("INSERT INTO terminal_work_calls(handle,work,plugin,deployment,tool,launch,finish,device,stage,settled,way) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,CASE WHEN ?5='terminal_exec' THEN 'sent' END,?9,CASE WHEN ?8 IS NULL THEN NULL WHEN ?9 THEN 'plugin' ELSE 'host' END)
        ON CONFLICT(handle) DO UPDATE SET finish=excluded.finish,settled=excluded.settled,way=excluded.way,manager=NULL WHERE stage IS excluded.stage AND run IS NULL AND work IS excluded.work AND plugin=excluded.plugin AND deployment=excluded.deployment AND tool=excluded.tool AND launch IS excluded.launch AND device IS excluded.device RETURNING handle").bind(h).bind(w).bind(&r.plugin).bind(deployment).bind(&r.name).bind(launch).bind(finish).bind(device).bind(relayed).fetch_one(&mut *db).await?;
    if device.is_some() {
        // The plugin is given nothing of it.
        return Ok(());
    }
    let events:Vec<i64>=sqlx::query_scalar("SELECT e.id FROM events e WHERE e.raw_actor IS NOT NULL AND e.id IN(SELECT source FROM executions WHERE id=?1 UNION SELECT event FROM main_dependencies WHERE execution=?1 UNION SELECT event FROM work_sources WHERE work=(SELECT work FROM terminal_work_calls WHERE handle=?2))").bind(&r.execution).bind(h).fetch_all(&mut *db).await?;
    for event in events {
        source::acquire(db, &r.plugin, h, event).await?;
    }
    Ok(())
}

#[derive(Clone, Copy, PartialEq)]
enum Access {
    Dispatch,
    Callback,
    Receipt,
}
async fn scope(
    db: &mut SqliteConnection,
    h: &str,
    plugin: &str,
    generation: &str,
    access: Access,
) -> Result<Value> {
    domain::active(db, plugin, generation, "terminal.work").await?;
    domain::active(db, plugin, generation, "tool.call").await?;
    domain::active(db, plugin, generation, "forget.owner").await?;
    let r=sqlx::query("SELECT t.work,t.tool,t.launch,t.run,c.operation,c.execution,c.state,c.generation,c.args,l.run AS target,l.work AS launched,lc.execution AS origin FROM terminal_work_calls t JOIN host_calls c USING(handle) JOIN host_installations i ON i.plugin=t.plugin AND i.revision=c.revision JOIN core_meta a ON a.key='plugin-approval:'||t.plugin AND json_extract(a.value,'$.deployment')=t.deployment LEFT JOIN terminal_work_calls l ON l.handle=t.launch AND l.deployment=t.deployment AND l.plugin=t.plugin LEFT JOIN host_calls lc ON lc.handle=l.handle WHERE t.handle=? AND t.plugin=? AND t.device IS NULL").bind(h).bind(plugin).fetch_one(&mut *db).await?;
    let tool: &str = r.get("tool");
    let exec: &str = r.get("execution");
    let w: Option<&str> = r.get("work");
    let state: &str = r.get("state");
    stays(db, exec, w).await?;
    let recovery = tool == "terminal_exec" && matches!(state, "unknown" | "confirmed");
    if access != Access::Receipt
        && !recovery
        && (generation != r.get::<&str, _>("generation")
            || !(state == "dispatched" || access == Access::Dispatch && state == "queued"))
    {
        return Err("terminal call is no longer dispatched".into());
    }
    let args: Value = serde_json::from_str(r.get("args"))?;
    let (mode, run) = if tool == "terminal_exec" {
        (
            if recovery || r.get::<Option<&str>, _>("run").is_some() {
                "reconcile"
            } else {
                "launch"
            },
            r.get::<Option<&str>, _>("run"),
        )
    } else {
        let origin: &str = r
            .try_get::<Option<&str>, _>("origin")?
            .ok_or("missing launch")?;
        if !reaches(
            db,
            exec,
            w,
            origin,
            r.get("launched"),
            tool == "terminal_read",
        )
        .await?
            || r.get::<Option<&str>, _>("target") != args["run_id"].as_str()
        {
            return Err("run outside original launch".into());
        }
        let mode = if tool == "terminal_read" {
            "read"
        } else {
            args["action"]
                .as_str()
                .filter(|a| matches!(*a, "input" | "interrupt" | "cancel" | "close"))
                .ok_or("invalid terminal action")?
        };
        (mode, r.get::<Option<&str>, _>("target"))
    };
    // Without a Work the execution stands in its place: the plugin wire has no field for its absence.
    Ok(
        json!({"handle":h,"execution":exec,"work_id":w.unwrap_or(exec),"installation":plugin,"operation":r.get::<&str,_>("operation"),"request_id":h,"launch_request":r.get::<Option<&str>,_>("launch").unwrap_or(h),"run_id":run,"mode":mode,"tool":tool}),
    )
}
pub(super) async fn check(
    db: &mut SqliteConnection,
    h: &str,
    plugin: &str,
    generation: &str,
) -> Result<()> {
    let known: Option<(bool, Option<String>, String)> = sqlx::query_as("SELECT t.device IS NOT NULL,t.work,c.execution FROM terminal_work_calls t JOIN host_calls c USING(handle) WHERE t.handle=?")
        .bind(h)
        .fetch_optional(&mut *db)
        .await?;
    match known {
        None => Ok(()),
        // The Host runs it itself: the plugin's grants say nothing about it.
        Some((true, work, exec)) => stays(db, &exec, work.as_deref()).await,
        Some(_) => scope(db, h, plugin, generation, Access::Dispatch)
            .await
            .map(|_| ()),
    }
}
pub(super) async fn receipt(
    db: &mut SqliteConnection,
    h: &str,
    plugin: &str,
    generation: &str,
) -> Result<bool> {
    let known: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM terminal_work_calls WHERE handle=? AND device IS NULL)",
    )
    .bind(h)
    .fetch_one(&mut *db)
    .await?;
    if known {
        scope(db, h, plugin, generation, Access::Receipt).await?;
    }
    Ok(known)
}
pub(super) async fn callback(
    db: &mut SqliteConnection,
    plugin: &str,
    generation: &str,
    method: &str,
    p: &Value,
) -> Result<Value> {
    let h = p["handle"].as_str().ok_or("missing original handle")?;
    let s = scope(db, h, plugin, generation, Access::Callback).await?;
    if method == "terminal.scope" {
        return Ok(s);
    }
    if s["tool"] != "terminal_exec" || p["request_id"] != h {
        return Err("receipt is not for the original launch".into());
    }
    let run = p["run_id"].as_str().ok_or("missing Manager run")?;
    if !bind(db, h, run).await? {
        return Err("receipt is not for the original launch".into());
    }
    Ok(json!({"request_id":h,"run_id":run}))
}
/// Who carries this command to its computer, as it was decided when its record was written. None without one.
pub(crate) async fn carried_by_host(db: &mut SqliteConnection, h: &str) -> Result<Option<bool>> {
    Ok(sqlx::query_scalar(
        "SELECT way='host' FROM terminal_work_calls WHERE handle=? AND way IS NOT NULL",
    )
    .bind(h)
    .fetch_optional(db)
    .await?)
}

/// Bind a command to its run. False when the record has another run, or another command has this one.
async fn bind(db: &mut SqliteConnection, h: &str, run: &str) -> Result<bool> {
    // An ended or a bound record stays as it is; a lost one goes on.
    let bound = sqlx::query("UPDATE OR IGNORE terminal_work_calls SET run=?2,settled=CASE WHEN stage='unknown' THEN 0 ELSE settled END,doubt=NULL,doubted=NULL,
        stage=CASE WHEN stage IN('sent','unknown') THEN 'bound' ELSE stage END
        WHERE handle=?1 AND stage IN('sent','bound','ended','unknown') AND (run IS NULL OR run=?2)")
        .bind(h)
        .bind(run)
        .execute(&mut *db)
        .await?;
    let bound = bound.rows_affected() == 1;
    if bound {
        crate::work::command_found(db, h).await?;
    }
    Ok(bound)
}

/// The exit of a run as the place it ran in reported it.
pub struct Exit {
    pub handle: String,
    pub run: String,
    pub status: String,
    pub code: Option<i64>,
    /// Why it ended, when it did not end by itself.
    pub reason: Option<String>,
    /// The Manager that said so.
    pub manager: Option<String>,
}
impl Exit {
    /// The exit in an answer about a run, or None while the run goes on.
    pub(crate) fn of(handle: &str, result: &Value) -> Option<Self> {
        let status = result["status"].as_str()?;
        if result["pending"] != false
            || result["admitted"] == false
            || !matches!(status, "succeeded" | "failed" | "cancelled")
        {
            return None;
        }
        let timed_out = (result["timed_out"] == true).then_some("timeout");
        Some(Self {
            handle: handle.into(),
            run: result["run_id"].as_str()?.into(),
            status: status.into(),
            code: result["exit_code"].as_i64(),
            reason: result["error"].as_str().or(timed_out).map(str::to_owned),
            manager: None,
        })
    }
}

/// What a look at a command that is not settled found out.
pub enum Found {
    /// It is about to be handed to this Manager.
    Towards { handle: String, manager: String },
    /// Its run goes on.
    Runs {
        handle: String,
        run: String,
        manager: Option<String>,
    },
    /// Nobody can say for now how it stands: `untold` by whoever answers, or `away` when none does.
    Doubted { handle: String, doubt: &'static str },
    /// It ended.
    Ended(Exit),
    /// It never started.
    Refused { handle: String },
    /// It cannot be found any more. `settled` when the one that would know said so; else a late report of
    /// it still counts.
    Lost {
        handle: String,
        reason: &'static str,
        settled: bool,
    },
    /// Its exit is acknowledged where it ran.
    Settled { handle: String },
    /// An order to stop it was refused, and it still runs: the next one is a new request.
    Unstopped { handle: String },
    /// Nothing holds this Work's accepted finish any more.
    Released { work: String },
}
/// Store it. False when the command is not this Host's.
pub(super) async fn found(db: &mut SqliteConnection, found: &Found) -> Result<bool> {
    match found {
        Found::Ended(exit) => ended(db, exit, None).await,
        Found::Settled { handle } => {
            let settled = sqlx::query(
                "UPDATE terminal_work_calls SET settled=1 WHERE handle=? AND stage IS NOT NULL",
            )
            .bind(handle)
            .execute(db)
            .await?;
            Ok(settled.rows_affected() == 1)
        }
        Found::Towards { handle, manager } => {
            let towards = sqlx::query(
                "UPDATE terminal_work_calls SET manager=? WHERE handle=? AND stage='sent' AND device IS NULL",
            )
            .bind(manager)
            .bind(handle)
            .execute(db)
            .await?;
            Ok(towards.rows_affected() == 1)
        }
        Found::Unstopped { handle } => {
            let again = sqlx::query(
                "UPDATE terminal_work_calls SET stops=stops+1 WHERE handle=? AND stage='bound'",
            )
            .bind(handle)
            .execute(db)
            .await?;
            Ok(again.rows_affected() == 1)
        }
        Found::Released { work } => {
            crate::work::released(db, work).await?;
            Ok(true)
        }
        Found::Doubted { handle, doubt } => {
            let doubted = sqlx::query("UPDATE terminal_work_calls SET doubt=?1,doubted=unixepoch() WHERE handle=?2 AND stage IN('sent','bound') AND doubt IS NOT ?1")
                .bind(doubt)
                .bind(handle)
                .execute(db)
                .await?;
            Ok(doubted.rows_affected() == 1)
        }
        Found::Runs {
            handle,
            run,
            manager,
        } => {
            let Some(record) = record(db, handle).await? else {
                return Ok(false);
            };
            if record.erased {
                forget(db, handle, &record, false).await?;
            } else if !bind(db, handle, run).await? {
                return Err("receipt is not for the original launch".into());
            }
            held_by(db, handle, manager.as_deref()).await?;
            Ok(true)
        }
        Found::Refused { handle } => {
            let detail = "这条命令没有开始执行。";
            close(db, handle, "refused", "refused", detail, true, None).await
        }
        Found::Lost {
            handle,
            reason,
            settled,
        } => {
            let detail = "这条命令的结果已经查不到，可能执行过；先核对它的产物，不要直接重跑。";
            close(db, handle, "unknown", reason, detail, *settled, None).await
        }
    }
}
/// The Manager that has the run is the one to ask from now on.
async fn held_by(db: &mut SqliteConnection, h: &str, manager: Option<&str>) -> Result<()> {
    if let Some(manager) = manager {
        sqlx::query("UPDATE terminal_work_calls SET manager=? WHERE handle=?")
            .bind(manager)
            .bind(h)
            .execute(db)
            .await?;
    }
    Ok(())
}
/// A forgotten command keeps neither run nor exit, whatever still comes of it. Only then is nothing held by
/// it, and what waited for it goes on. `settled` when nothing more is expected of it.
async fn forget(db: &mut SqliteConnection, h: &str, record: &Record, settled: bool) -> Result<()> {
    sqlx::query("UPDATE terminal_work_calls SET run=NULL,ended=NULL,exit_code=NULL,stage='unknown',settled=max(settled,?) WHERE handle=? AND stage!='refused'")
        .bind(settled)
        .bind(h)
        .execute(&mut *db)
        .await?;
    if let Some(work) = &record.work {
        crate::work::command_ended(db, work, &record.exec, None).await?;
    }
    Ok(())
}
/// End a record without an exit, and tell its Work. `told` says whether the caller has the refusal itself, where
/// that is known better than from the state of its call.
async fn close(
    db: &mut SqliteConnection,
    h: &str,
    stage: &str,
    reason: &str,
    detail: &str,
    settled: bool,
    told: Option<bool>,
) -> Result<bool> {
    let Some(record) = record(db, h).await? else {
        return Ok(false);
    };
    if record.erased && stage != "refused" {
        forget(db, h, &record, settled).await?;
        return Ok(true);
    }
    let open: Option<(Option<String>, i64)> = sqlx::query_as("UPDATE terminal_work_calls SET stage=?2,settled=?3,losses=losses+1 WHERE handle=?1 AND stage IN('sent','bound') RETURNING run,losses")
        .bind(h)
        .bind(stage)
        .bind(settled)
        .fetch_optional(&mut *db)
        .await?;
    let Some((run, losses)) = open else {
        // Forgotten or already closed: there is only nothing more to expect.
        sqlx::query("UPDATE terminal_work_calls SET settled=max(settled,?) WHERE handle=? AND stage='unknown'")
            .bind(settled)
            .bind(h)
            .execute(db)
            .await?;
        return Ok(true);
    };
    if let Some(work) = record.work {
        // The call itself fails, or failed, for its caller.
        let failed: bool =
            sqlx::query_scalar("SELECT state='failed' FROM host_calls WHERE handle=?")
                .bind(h)
                .fetch_one(&mut *db)
                .await?;
        let told = told.unwrap_or(failed);
        let status = if stage == "refused" { "failed" } else { stage };
        let notice = json!({"request_id":h,"run_id":run,"status":status,"pending":false,
            "error":reason,"detail":detail})
        .to_string();
        // Each loss has its own notice: what was said of an earlier one stays as it was.
        let key = format!("lost:{h}:{losses}");
        let notice = (!(record.erased || told && stage == "refused"))
            .then_some((key.as_str(), notice.as_str()));
        crate::work::command_ended(db, &work, &record.exec, notice).await?;
    }
    Ok(true)
}

struct Record {
    exec: String,
    work: Option<String>,
    run: Option<String>,
    ended: bool,
    /// It was sent to a computer, which has its acknowledgement with the answer to its report.
    remote: bool,
    /// A source of the launch or of its Work was forgotten.
    erased: bool,
}
async fn record(db: &mut SqliteConnection, h: &str) -> Result<Option<Record>> {
    let row = sqlx::query("SELECT t.work,t.run,t.ended IS NOT NULL AS ended,t.device IS NOT NULL AS remote,c.execution FROM terminal_work_calls t JOIN host_calls c USING(handle) WHERE t.handle=? AND t.tool='terminal_exec'")
        .bind(h)
        .fetch_optional(&mut *db)
        .await?;
    let Some(row) = row else {
        return Ok(None);
    };
    let exec: String = row.get("execution");
    let work: Option<String> = row.get("work");
    let erased = forgotten(db, &exec, work.as_deref()).await?;
    Ok(Some(Record {
        exec,
        work,
        run: row.get("run"),
        ended: row.get("ended"),
        remote: row.get("remote"),
        erased,
    }))
}
/// Record an exit once and tell the Work that launched the run. False when the launch is not this Host's.
/// `reader` is the Work that read the exit itself and needs no notice.
pub(crate) async fn ended(
    db: &mut SqliteConnection,
    exit: &Exit,
    reader: Option<&str>,
) -> Result<bool> {
    let Some(record) = record(db, &exit.handle).await? else {
        return Ok(false);
    };
    if record.erased {
        forget(db, &exit.handle, &record, record.remote).await?;
        return Ok(true);
    }
    let work = record.work.as_deref();
    if record.run.is_some_and(|run| run != exit.run) {
        return Err("receipt is not for the original launch".into());
    }
    let read = work.is_some() && reader == work;
    if record.ended {
        if let Some(work) = work.filter(|_| read) {
            crate::work::command_read(db, work, &record.exec, &exit.handle).await?;
        }
        return Ok(true);
    }
    // The Manager keeps an exit until it is acknowledged. A computer has its acknowledgement with the
    // answer to its report.
    held_by(db, &exit.handle, exit.manager.as_deref()).await?;
    sqlx::query("UPDATE terminal_work_calls SET run=?,stage='ended',ended=?,exit_code=?,settled=device IS NOT NULL WHERE handle=?")
        .bind(&exit.run)
        .bind(&exit.status)
        .bind(exit.code)
        .bind(&exit.handle)
        .execute(&mut *db)
        .await?;
    crate::work::command_found(db, &exit.handle).await?;
    if let Some(work) = work {
        let key = format!("completion:{}", exit.handle);
        let notice = (!read).then(|| {
            json!({"request_id":exit.handle,"run_id":exit.run,"status":exit.status,"pending":false,
                "exit_code":exit.code,"error":exit.reason,
                "detail":"通过原工具查询原 run_id 的回执与产物，不能重跑原操作。"})
            .to_string()
        });
        let notice = notice.as_deref().map(|notice| (key.as_str(), notice));
        crate::work::command_ended(db, work, &record.exec, notice).await?;
    }
    Ok(true)
}
/// What the answer to a call says of the run it is about, in time or late, whether the call itself reads as
/// done or as failed: an answer that names a run is never a refusal of it, and one with an error may be of a
/// run that goes on. Only the word of whoever did not admit it says that it never ran. `delivered` says whether
/// the caller reads this answer: one that comes too late, or that nobody may see, was read by no Work.
pub(super) async fn observed(
    db: &mut SqliteConnection,
    h: &str,
    body: &Value,
    delivered: bool,
) -> Result<()> {
    let known: Option<(Option<String>, String, Option<String>)> = sqlx::query_as("SELECT t.work,l.handle,l.run FROM terminal_work_calls t JOIN terminal_work_calls l ON l.handle=coalesce(t.launch,t.handle) WHERE t.handle=?")
        .bind(h)
        .fetch_optional(&mut *db)
        .await?;
    let Some((work, launch, run)) = known else {
        return Ok(());
    };
    let data = &body["data"];
    let erased = record(db, &launch)
        .await?
        .is_some_and(|record| record.erased);
    if launch == h && !erased {
        held_by(db, h, data["manager"].as_str()).await?;
    }
    let named = data["run_id"].as_str();
    let run = match (run, named) {
        (Some(run), _) => run,
        (None, Some(named)) if launch == h => {
            if !erased && !bind(db, h, named).await? {
                return Ok(());
            }
            named.to_owned()
        }
        (None, None) if launch == h && body["ok"] == false && data["admitted"] == false => {
            if body["error"] == "environment_replaced" {
                devices_api::forget_manager();
            }
            let detail = "这条命令没有开始执行。";
            close(db, h, "refused", "refused", detail, true, Some(delivered)).await?;
            return Ok(());
        }
        _ => return Ok(()),
    };
    if let Some(exit) = Exit::of(&launch, data)
        && exit.run == run
    {
        ended(db, &exit, work.as_deref().filter(|_| delivered)).await?;
    }
    Ok(())
}
/// Whether a command under `work`, at any depth, still has to end before it may finish. Without a
/// Manager the Host can ask, no exit in the environment would ever be reported, so none is waited for.
pub(crate) async fn holds(db: &mut SqliteConnection, work: &str) -> Result<bool> {
    Ok(sqlx::query_scalar("WITH RECURSIVE tree(id) AS(SELECT ?1 UNION SELECT w.id FROM work_nodes w JOIN tree t ON w.parent=t.id)
        SELECT EXISTS(SELECT 1 FROM tree JOIN terminal_work_calls t ON t.work=tree.id JOIN host_calls c USING(handle)
        WHERE t.stage IN('sent','bound') AND t.finish='wait' AND t.settled=0 AND c.state NOT IN('queued','not_dispatched') AND (t.device IS NOT NULL OR ?2))")
        .bind(work)
        .bind(devices_api::managed())
        .fetch_one(db)
        .await?)
}
/// Whether the end of the command `t` is waited for: by a Work that is not finished, its own or one above it,
/// which `holds` keeps from finishing or which waits for this very run.
pub(super) const WAITED: &str = "EXISTS(WITH RECURSIVE above(id) AS(SELECT t.work UNION SELECT w.parent FROM work_nodes w JOIN above b ON w.id=b.id WHERE w.parent IS NOT NULL)
    SELECT 1 FROM above b JOIN work_nodes w ON w.id=b.id WHERE w.status IN('active','need_input','queued') AND (t.finish='wait'
    OR EXISTS(SELECT 1 FROM work_waits x JOIN work_wait_terms m ON m.wait=x.id WHERE x.work=w.id
     AND x.state IN('proposed','armed') AND m.kind='owned_run' AND m.target=t.run)))";
/// Whether `run` was launched in `work` or in a Work under it.
pub(crate) async fn owned(db: &mut SqliteConnection, work: &str, run: &str) -> Result<bool> {
    let launched: Option<Option<String>> =
        sqlx::query_scalar("SELECT work FROM terminal_work_calls WHERE run=?")
            .bind(run)
            .fetch_optional(&mut *db)
            .await?;
    match launched.flatten() {
        Some(launched) => within(db, work, &launched).await,
        None => Ok(false),
    }
}
/// How a run of `work`'s tree ended, `unknown` where that can no longer be told, or None while it goes on.
pub(crate) async fn outcome(
    db: &mut SqliteConnection,
    work: &str,
    run: &str,
) -> Result<Option<String>> {
    if !owned(db, work, run).await? {
        return Ok(None);
    }
    Ok(
        sqlx::query_scalar("SELECT coalesce(ended,CASE WHEN stage='unknown' OR stage='bound' AND settled THEN 'unknown' END) FROM terminal_work_calls WHERE run=?")
            .bind(run)
            .fetch_one(db)
            .await?,
    )
}
/// The computer a command was sent to, by its run.
pub(crate) async fn device(db: &mut SqliteConnection, run: &str) -> Result<Option<String>> {
    Ok(sqlx::query_scalar(
        "SELECT device FROM terminal_work_calls WHERE run=? AND device IS NOT NULL LIMIT 1",
    )
    .bind(run)
    .fetch_optional(db)
    .await?)
}
/// How the command under this request stands now, for a view of it: its status, whether it goes on, and
/// its exit code. None without a record, or with one nobody follows.
pub(crate) async fn standing(
    db: &mut SqliteConnection,
    h: &str,
) -> Result<Option<(String, bool, Option<i64>)>> {
    Ok(sqlx::query_as("SELECT coalesce(ended,CASE stage WHEN 'bound' THEN 'running' WHEN 'refused' THEN 'failed' ELSE 'unknown' END),stage IN('sent','bound'),exit_code FROM terminal_work_calls WHERE handle=? AND stage IS NOT NULL AND NOT(stage IN('sent','bound') AND settled)")
        .bind(h)
        .fetch_optional(db)
        .await?)
}
