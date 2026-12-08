use super::clock::Trigger;
use crate::{
    Result,
    runtime::main::Config,
    work::tree::{Scope, tick},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// A field the caller may leave out (keep), set to null (clear) or give.
#[derive(Clone, Debug, Default, PartialEq)]
pub enum Field<T> {
    #[default]
    Keep,
    Clear,
    Set(T),
}
impl<T> Field<T> {
    fn or(self, prior: Option<T>) -> Option<T> {
        match self {
            Field::Keep => prior,
            Field::Clear => None,
            Field::Set(v) => Some(v),
        }
    }
}
/// What a schedule runs and when; on update, absent fields keep their current value.
#[derive(Clone, Debug, Default)]
pub struct Task {
    pub goal: Option<String>,
    pub name: Field<String>,
    pub trigger: Option<Trigger>,
    pub max_runs: Field<i64>,
}
/// A state change on one schedule.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Action {
    Pause,
    Resume,
    Cancel,
    RunNow,
}
impl Action {
    pub fn parse(name: &str) -> Option<Self> {
        Some(match name {
            "pause" => Action::Pause,
            "resume" => Action::Resume,
            "cancel" => Action::Cancel,
            "run_now" => Action::RunNow,
            _ => return None,
        })
    }
}
/// One get_schedules or manage_schedule call.
#[derive(Clone, Debug)]
pub enum Request {
    List {
        limit: Option<i64>,
        cursor: Option<String>,
    },
    Get {
        id: i64,
    },
    History {
        id: i64,
        limit: Option<i64>,
        cursor: Option<String>,
    },
    Create(Task),
    Update {
        id: i64,
        task: Task,
    },
    Change {
        id: i64,
        action: Action,
    },
}

async fn authorize(conn: &mut SqliteConnection, caller: &Scope, id: i64) -> Result<()> {
    let allowed:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM schedules s LEFT JOIN persons owner ON owner.id=s.owner
        LEFT JOIN persons p ON p.id=?1 LEFT JOIN persons root ON root.id=coalesce(p.current_root,p.id)
        WHERE s.id=?2 AND (s.owner=?1 OR (p.enabled AND root.enabled AND (root.admin OR root.id=coalesce(owner.current_root,owner.id)))))")
        .bind(&caller.principal).bind(id).fetch_one(conn).await?;
    if !allowed {
        return Err("schedule owner or current administrator required".into());
    }
    Ok(())
}
async fn definition(conn: &mut SqliteConnection, id: i64) -> Result<Value> {
    let r=sqlx::query("SELECT s.*,v.goal,v.name,v.trigger_json,v.zone FROM schedules s JOIN schedule_versions v ON v.schedule=s.id AND v.version=s.version WHERE s.id=? AND v.goal IS NOT NULL")
        .bind(id).fetch_one(conn).await?;
    Ok(
        json!({"id":id,"owner":r.get::<String,_>("owner"),"name":r.get::<Option<String>,_>("name"),"goal":r.get::<String,_>("goal"),
      "trigger":serde_json::from_str::<Value>(r.get("trigger_json"))?,"timezone":r.get::<String,_>("zone"),"version":r.get::<i64,_>("version"),"status":r.get::<String,_>("status"),
      "run_count":r.get::<i64,_>("run_count"),"max_runs":r.get::<Option<i64>,_>("max_runs"),"next_due_utc_ms":r.get::<Option<i64>,_>("next_due")}),
    )
}
async fn evidence(conn: &mut SqliteConnection, id: i64, version: i64, exec: &str) -> Result<()> {
    sqlx::query("INSERT OR IGNORE INTO schedule_sources SELECT ?1,?2,e.id FROM events e WHERE e.id IN (SELECT source FROM executions WHERE id=?3 UNION SELECT event FROM main_dependencies WHERE execution=?3)")
        .bind(id).bind(version).bind(exec).execute(conn).await?;
    Ok(())
}
struct Version<'a> {
    goal: &'a str,
    name: Option<&'a str>,
    trigger: &'a Trigger,
}
async fn write_version(
    conn: &mut SqliteConnection,
    id: i64,
    version: i64,
    v: Version<'_>,
    zone: &str,
    exec: &str,
) -> Result<()> {
    if v.goal.trim().is_empty() {
        return Err("nonblank goal required".into());
    }
    if v.name.is_some_and(|s| s.trim().is_empty()) {
        return Err("public name must be nonblank".into());
    }
    sqlx::query("INSERT INTO schedule_versions VALUES(?,?,?,?,?,?)")
        .bind(id)
        .bind(version)
        .bind(v.goal)
        .bind(v.name)
        .bind(serde_json::to_string(v.trigger)?)
        .bind(zone)
        .execute(&mut *conn)
        .await?;
    evidence(conn, id, version, exec).await
}
fn max_runs(cap: Option<i64>) -> Result<Option<i64>> {
    match cap {
        Some(n) if n <= 0 => Err("positive max_runs required".into()),
        other => Ok(other),
    }
}
async fn create(
    conn: &mut SqliteConnection,
    cfg: &Config,
    scope: &Scope,
    exec: &str,
    task: Task,
    now: i64,
) -> Result<Value> {
    let source:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM persons WHERE id=?1 AND enabled) OR EXISTS(SELECT 1 FROM main_origins WHERE ref=?1 AND kind='self' AND enabled)")
        .bind(&scope.principal).fetch_one(&mut *conn).await?;
    if !source {
        return Err("an original person or registered SELF is required".into());
    }
    let trigger = task.trigger.as_ref().ok_or("trigger required")?;
    let goal = task.goal.as_deref().ok_or("nonblank goal required")?;
    let name = task.name.clone().or(None);
    let zone = cfg.timezone.as_deref().unwrap_or("Asia/Shanghai");
    let due = trigger.initial(now, zone)?;
    // A SELF group has only the explicitly selected receiver. Never infer it from the latest human.
    let stage:Option<String>=sqlx::query_scalar("SELECT g.stage FROM recovered_groups g JOIN entries e ON e.id=?1 AND e.scope='group'
        WHERE json_extract(e.space,'$[0]')='qq' AND json_extract(e.space,'$[1]')=g.namespace AND json_extract(e.space,'$[2]')=g.native_group AND g.enabled AND g.stage IS NOT NULL
        AND EXISTS(SELECT 1 FROM main_origins WHERE ref=?2 AND kind='self')").bind(&scope.entry).bind(&scope.principal).fetch_optional(&mut *conn).await?;
    let id:i64=sqlx::query_scalar("INSERT INTO schedules(owner,creator_execution,entry,status,next_due,max_runs,self_receiver) VALUES(?,?,?,'active',?,?,?) RETURNING id")
        .bind(&scope.principal).bind(exec).bind(&scope.entry).bind(due).bind(max_runs(task.max_runs.clone().or(None))?).bind(stage).fetch_one(&mut *conn).await?;
    let version = Version {
        goal,
        name: name.as_deref(),
        trigger,
    };
    write_version(conn, id, 1, version, zone, exec).await?;
    let mut result = definition(conn, id).await?;
    result["confirmation"] = json!("persisted");
    Ok(result)
}
async fn update(
    conn: &mut SqliteConnection,
    id: i64,
    exec: &str,
    task: Task,
    now: i64,
) -> Result<Value> {
    let current = definition(conn, id).await?;
    if matches!(current["status"].as_str(), Some("cancelled" | "completed")) {
        return Err("terminal schedule".into());
    }
    let zone = current["timezone"]
        .as_str()
        .ok_or("missing schedule timezone")?;
    let prior: Trigger = serde_json::from_value(current["trigger"].clone())?;
    let trigger = task.trigger.clone().unwrap_or_else(|| prior.clone());
    let goal = task
        .goal
        .clone()
        .or_else(|| current["goal"].as_str().map(str::to_owned))
        .ok_or("nonblank goal required")?;
    let name = task
        .name
        .clone()
        .or(current["name"].as_str().map(str::to_owned));
    let changed = trigger != prior;
    let due = if changed {
        Some(trigger.initial(now, zone)?)
    } else {
        current["next_due_utc_ms"].as_i64()
    };
    let version = current["version"].as_i64().ok_or("missing version")? + 1;
    let next = Version {
        goal: &goal,
        name: name.as_deref(),
        trigger: &trigger,
    };
    write_version(conn, id, version, next, zone, exec).await?;
    // The creating event remains the basis for every version, even across an admin edit.
    let creator: String = sqlx::query_scalar("SELECT creator_execution FROM schedules WHERE id=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    evidence(conn, id, version, &creator).await?;
    let cap = max_runs(task.max_runs.or(current["max_runs"].as_i64()))?;
    sqlx::query("UPDATE schedules SET version=?,max_runs=?,next_due=? WHERE id=?")
        .bind(version)
        .bind(cap)
        .bind(due)
        .bind(id)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE schedules SET status='completed',next_due=NULL WHERE id=? AND max_runs<=run_count AND NOT EXISTS(SELECT 1 FROM schedule_occurrences WHERE schedule=? AND status='running')")
        .bind(id).bind(id).execute(&mut *conn).await?;
    definition(conn, id).await
}
fn page(limit: Option<i64>, cursor: Option<&str>) -> Result<(i64, u32)> {
    // A1 lists up to 50 by default; the contract bounds limit, the store bounds nothing more.
    let limit = limit.unwrap_or(50).max(1);
    let offset = cursor.unwrap_or("0").parse::<u32>()?;
    Ok((limit, offset))
}
async fn list(
    conn: &mut SqliteConnection,
    limit: Option<i64>,
    cursor: Option<&str>,
) -> Result<Value> {
    let (limit, offset) = page(limit, cursor)?;
    let rows=sqlx::query("SELECT s.id,v.name,s.status,s.next_due FROM schedules s JOIN schedule_versions v ON v.schedule=s.id AND v.version=s.version ORDER BY s.id LIMIT ?1 OFFSET ?2")
        .bind(limit+1).bind(offset).fetch_all(conn).await?;
    let items:Vec<_>=rows.iter().take(limit as usize).map(|r|json!({"id":r.get::<i64,_>("id"),"name":r.get::<Option<String>,_>("name"),"status":r.get::<String,_>("status"),"next_due_utc_ms":r.get::<Option<i64>,_>("next_due")})).collect();
    Ok(
        json!({"schedules":items,"next_cursor":(rows.len()>limit as usize).then(||(i64::from(offset)+limit).to_string())}),
    )
}
async fn history(
    conn: &mut SqliteConnection,
    id: i64,
    limit: Option<i64>,
    cursor: Option<&str>,
) -> Result<Value> {
    let (limit, offset) = page(limit, cursor)?;
    let rows=sqlx::query("SELECT o.*,v.goal FROM schedule_occurrences o JOIN schedule_versions v ON v.schedule=o.schedule AND v.version=o.version WHERE o.schedule=? ORDER BY o.id DESC LIMIT ? OFFSET ?")
        .bind(id).bind(limit+1).bind(offset).fetch_all(conn).await?;
    let runs:Vec<_>=rows.iter().take(limit as usize).map(|r|json!({"execution":r.get::<String,_>("execution"),"version":r.get::<i64,_>("version"),"planned_utc_ms":r.get::<i64,_>("planned_utc"),"definition":r.get::<Option<String>,_>("goal"),"owner":r.get::<String,_>("owner"),"status":r.get::<String,_>("status"),"work":r.get::<Option<String>,_>("work"),"diagnostic":r.get::<Option<String>,_>("diagnostic")})).collect();
    Ok(
        json!({"runs":runs,"next_cursor":(rows.len()>limit as usize).then(||(i64::from(offset)+limit).to_string())}),
    )
}
pub(crate) async fn action(
    conn: &mut SqliteConnection,
    cfg: &Config,
    scope: &Scope,
    exec: &str,
    request: &Request,
) -> Result<Value> {
    let now = tick()?;
    match request.clone() {
        Request::List { limit, cursor } => list(conn, limit, cursor.as_deref()).await,
        Request::Create(task) => create(conn, cfg, scope, exec, task, now).await,
        Request::Get { id } => {
            authorize(conn, scope, id).await?;
            definition(conn, id).await
        }
        Request::History { id, limit, cursor } => {
            authorize(conn, scope, id).await?;
            history(conn, id, limit, cursor.as_deref()).await
        }
        Request::Update { id, task } => {
            authorize(conn, scope, id).await?;
            update(conn, id, exec, task, now).await
        }
        Request::Change { id, action } => {
            authorize(conn, scope, id).await?;
            let changed = state_change(conn, id, action, now).await?;
            Ok(json!({"id":id,"changed":changed}))
        }
    }
}
pub(crate) async fn state_change(
    conn: &mut SqliteConnection,
    id: i64,
    action: Action,
    now: i64,
) -> Result<bool> {
    let sql = match action {
        Action::Pause => {
            "UPDATE schedules SET status='paused' WHERE id=?1 AND status NOT IN('cancelled','completed')"
        }
        Action::Resume => {
            "UPDATE schedules SET status='active',next_due=coalesce(next_due,?2) WHERE id=?1 AND status IN('paused','failed','blocked') AND EXISTS(SELECT 1 FROM schedule_versions v WHERE v.schedule=?1 AND v.version=schedules.version AND v.goal IS NOT NULL)"
        }
        Action::Cancel => {
            "UPDATE schedules SET status='cancelled',next_due=NULL WHERE id=?1 AND status IN('active','paused')"
        }
        Action::RunNow => {
            "UPDATE schedules SET next_due=?2,status='active' WHERE id=?1 AND status NOT IN('cancelled','completed') AND EXISTS(SELECT 1 FROM schedule_versions v WHERE v.schedule=?1 AND v.version=schedules.version AND v.goal IS NOT NULL)"
        }
    };
    let mut q = sqlx::query(sql).bind(id);
    if sql.contains("?2") {
        q = q.bind(now);
    }
    Ok(q.execute(&mut *conn).await?.rows_affected() > 0)
}
