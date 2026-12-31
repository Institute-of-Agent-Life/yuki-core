//! Bind a Manager request and its observed run to the original Work, or to the original execution of a
//! turn that has none, not model arguments.
use super::{calls::Request, domain, personal::devices_api};
use crate::{Result, privacy::source, runtime::effects, tools::contract::Refusal};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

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
/// Whose turn it is: the person behind it or behind the run that delegated it, or else its registered origin.
async fn requester(db: &mut SqliteConnection, exec: &str) -> Result<String> {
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
    if erased(db, origin).await? {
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
    if ["work_id", "execution", "env", "request_id"]
        .iter()
        .any(|k| r.args.get(k).is_some())
    {
        return Err("server terminal scope is supplied by the Host".into());
    }
    if let Some(device) = r.args.get("device_id") {
        // A command on the requester's own computer runs through the connection this plugin or
        // the Host holds to it, never in a server Work; the device's owner is checked at dispatch.
        let device = device.as_str().ok_or("device_id must be a string")?;
        if !crate::host::personal::device_link::linked(db, device).await?
            && (r.name != "terminal_exec"
                || !crate::host::personal::connector::live(db, &r.plugin, device).await?)
        {
            return Err("no open connection to this computer".into());
        }
        return Ok(());
    }
    domain::active(db, &r.plugin, generation, "terminal.work").await?;
    let w = place(db, &r.execution).await?;
    let finish = (r.name == "terminal_exec").then(|| finish(&r.args));
    if finish == Some("close") && w.is_none() {
        return Err(Refusal::new(
            "close_on_finish_requires_work",
            "on_finish=close 只随所属任务关闭命令，这里没有任务，本次没有执行",
        )
        .into());
    }
    let deployment: String = sqlx::query_scalar(
        "SELECT json_extract(value,'$.deployment') FROM core_meta WHERE key='plugin-approval:'||?",
    )
    .bind(&r.plugin)
    .fetch_one(&mut *db)
    .await?;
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
        // Someone else's run is answered as one that does not exist.
        let unknown = || Refusal::new("run_not_found", "没有这个命令 id；用 run_command 返回的 id");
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
    // A proven unsent call can return only on the exact frozen scope.
    sqlx::query_scalar::<_,String>("INSERT INTO terminal_work_calls(handle,work,plugin,deployment,tool,launch,finish) VALUES(?,?,?,?,?,?,?) ON CONFLICT(handle) DO UPDATE SET handle=excluded.handle WHERE work IS excluded.work AND plugin=excluded.plugin AND deployment=excluded.deployment AND tool=excluded.tool AND launch IS excluded.launch AND finish IS excluded.finish RETURNING handle").bind(h).bind(w).bind(&r.plugin).bind(deployment).bind(&r.name).bind(launch).bind(finish).fetch_one(&mut *db).await?;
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
    let r=sqlx::query("SELECT t.work,t.tool,t.launch,t.run,c.operation,c.execution,c.state,c.generation,c.args,l.run AS target,l.work AS launched,lc.execution AS origin FROM terminal_work_calls t JOIN host_calls c USING(handle) JOIN host_installations i ON i.plugin=t.plugin AND i.revision=c.revision JOIN core_meta a ON a.key='plugin-approval:'||t.plugin AND json_extract(a.value,'$.deployment')=t.deployment LEFT JOIN terminal_work_calls l ON l.handle=t.launch AND l.deployment=t.deployment AND l.plugin=t.plugin LEFT JOIN host_calls lc ON lc.handle=l.handle WHERE t.handle=? AND t.plugin=?").bind(h).bind(plugin).fetch_one(&mut *db).await?;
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
    let known: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM terminal_work_calls WHERE handle=?)")
            .bind(h)
            .fetch_one(&mut *db)
            .await?;
    if known {
        scope(db, h, plugin, generation, Access::Dispatch).await?;
    }
    Ok(())
}
pub(super) async fn receipt(
    db: &mut SqliteConnection,
    h: &str,
    plugin: &str,
    generation: &str,
) -> Result<bool> {
    let known: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM terminal_work_calls WHERE handle=?)")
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
    sqlx::query_scalar::<_,String>("UPDATE terminal_work_calls SET run=?2 WHERE handle=?1 AND (run IS NULL OR run=?2) RETURNING run").bind(h).bind(run).fetch_one(db).await?;
    Ok(json!({"request_id":h,"run_id":run}))
}

/// The exit of a run as its Manager reported it.
pub struct Exit {
    pub handle: String,
    pub run: String,
    pub status: String,
    pub code: Option<i64>,
}
impl Exit {
    /// The exit in a Manager's answer, or None while the run goes on.
    pub(super) fn of(handle: &str, result: &Value) -> Option<Self> {
        let status = result["status"].as_str()?;
        if result["pending"] != false || !matches!(status, "succeeded" | "failed" | "cancelled") {
            return None;
        }
        Some(Self {
            handle: handle.into(),
            run: result["run_id"].as_str()?.into(),
            status: status.into(),
            code: result["exit_code"].as_i64(),
        })
    }
}
/// Record an exit once and tell the Work that launched the run. False when the launch is not this Host's.
/// `reader` is the Work that read the exit itself and needs no notice.
pub(super) async fn ended(
    db: &mut SqliteConnection,
    exit: &Exit,
    reader: Option<&str>,
) -> Result<bool> {
    let row = sqlx::query("SELECT t.work,t.run,t.ended,c.execution,EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event WHERE s.work=t.work) AS gone FROM terminal_work_calls t JOIN host_calls c USING(handle) WHERE t.handle=? AND t.tool='terminal_exec'")
        .bind(&exit.handle)
        .fetch_optional(&mut *db)
        .await?;
    let Some(row) = row else {
        return Ok(false);
    };
    let exec: &str = row.get("execution");
    let work: Option<&str> = row.get("work");
    let gone: bool = row.get("gone");
    if gone || erased(db, exec).await? {
        // A forgotten launch keeps no receipt. A Work that outlives it stops waiting for it.
        if let Some(work) = work.filter(|_| !gone) {
            crate::work::command_ended(db, work, exec, &exit.handle, None).await?;
        }
        return Ok(true);
    }
    if row
        .get::<Option<&str>, _>("run")
        .is_some_and(|run| run != exit.run)
    {
        return Err("receipt is not for the original launch".into());
    }
    let read = work.is_some() && reader == work;
    if row.get::<Option<&str>, _>("ended").is_some() {
        if let Some(work) = work.filter(|_| read) {
            crate::work::command_read(db, work, exec, &exit.handle).await?;
        }
        return Ok(true);
    }
    sqlx::query("UPDATE terminal_work_calls SET run=?,ended=?,exit_code=? WHERE handle=?")
        .bind(&exit.run)
        .bind(&exit.status)
        .bind(exit.code)
        .bind(&exit.handle)
        .execute(&mut *db)
        .await?;
    if let Some(work) = work {
        let notice = (!read).then(|| {
            json!({"request_id":exit.handle,"run_id":exit.run,"status":exit.status,"pending":false,
                "exit_code":exit.code,"detail":"通过原工具查询原 run_id 的回执与产物，不能重跑原操作。"})
            .to_string()
        });
        crate::work::command_ended(db, work, exec, &exit.handle, notice.as_deref()).await?;
    }
    Ok(true)
}
/// A settled call whose answer says the run has ended is that run's exit too.
pub(super) async fn observed(db: &mut SqliteConnection, h: &str, body: &Value) -> Result<()> {
    let found: Option<(Option<String>, String, Option<String>)> = sqlx::query_as("SELECT t.work,l.handle,l.run FROM terminal_work_calls t JOIN terminal_work_calls l ON l.handle=coalesce(t.launch,t.handle) WHERE t.handle=?")
        .bind(h)
        .fetch_optional(&mut *db)
        .await?;
    if let Some((reader, launch, Some(run))) = found
        && let Some(exit) = Exit::of(&launch, &body["data"])
        && exit.run == run
    {
        ended(db, &exit, reader.as_deref()).await?;
    }
    Ok(())
}
/// Whether a command under `work`, at any depth, still has to exit before it may finish. Without a
/// Manager the Host can ask, no exit would ever be reported, so none is waited for.
pub(crate) async fn holds(db: &mut SqliteConnection, work: &str) -> Result<bool> {
    if !devices_api::managed() {
        return Ok(false);
    }
    Ok(sqlx::query_scalar("WITH RECURSIVE tree(id) AS(SELECT ?1 UNION SELECT w.id FROM work_nodes w JOIN tree t ON w.parent=t.id)
        SELECT EXISTS(SELECT 1 FROM tree JOIN terminal_work_calls c ON c.work=tree.id
        WHERE c.tool='terminal_exec' AND c.run IS NOT NULL AND c.ended IS NULL AND coalesce(c.finish,'wait')='wait')")
        .bind(work)
        .fetch_one(db)
        .await?)
}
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
/// How a run of `work`'s tree ended, or None while it goes on.
pub(crate) async fn outcome(
    db: &mut SqliteConnection,
    work: &str,
    run: &str,
) -> Result<Option<String>> {
    if !owned(db, work, run).await? {
        return Ok(None);
    }
    Ok(
        sqlx::query_scalar("SELECT ended FROM terminal_work_calls WHERE run=?")
            .bind(run)
            .fetch_one(db)
            .await?,
    )
}
