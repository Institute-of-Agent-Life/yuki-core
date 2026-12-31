use super::clock::Trigger;
use crate::{
    Result,
    runtime::{acting, main::Config},
    tools::contract::Refusal,
    work::tree::{Scope, tick},
};
use chrono::{DateTime, Utc};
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

/// The creator, their merged person and a current administrator may read and change a schedule; a turn has the rights
/// of the person it acts for. The refusal
/// says which of the two was asked, and what is still open (upstream #885).
async fn authorize(
    conn: &mut SqliteConnection,
    caller: &Scope,
    exec: &str,
    id: i64,
    reading: bool,
) -> Result<()> {
    let known: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM schedules WHERE id=?)")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    if !known {
        return Err("自动化任务不存在".into());
    }
    let person = acting::person(conn, exec).await?.map(|person| person.root);
    let allowed:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM schedules s LEFT JOIN persons owner ON owner.id=s.owner
        LEFT JOIN persons p ON p.id=coalesce(?3,?1) LEFT JOIN persons root ON root.id=coalesce(p.current_root,p.id)
        WHERE s.id=?2 AND (s.owner=?1 OR (p.enabled AND root.enabled AND (root.admin OR root.id=coalesce(owner.current_root,owner.id)))))")
        .bind(&caller.principal).bind(id).bind(person).fetch_one(conn).await?;
    if !allowed {
        let rest = if reading {
            "完整定义和运行记录只对创建者或超级管理员开放；不带 id 的 get_schedules 仍可读取摘要"
        } else {
            "本次未改动任何安排"
        };
        return Err(Refusal::new(
            "permission_denied",
            format!("任务存在，但当前主体不是创建者或超级管理员；{rest}"),
        )
        .into());
    }
    Ok(())
}
/// A stored instant in the schedule's own zone.
fn local(millis: i64, zone: &str) -> Result<String> {
    let instant = DateTime::<Utc>::from_timestamp_millis(millis).ok_or("invalid instant")?;
    let zone: chrono_tz::Tz = zone.parse()?;
    Ok(instant.with_timezone(&zone).to_rfc3339())
}
/// The label shown for a schedule nobody named. Its goal is never shown in its place.
pub(crate) fn label(id: i64, name: Option<String>) -> String {
    name.unwrap_or_else(|| format!("自动化 #{id}"))
}
pub(crate) async fn definition(conn: &mut SqliteConnection, id: i64) -> Result<Value> {
    let r=sqlx::query("SELECT s.*,v.goal,v.name,v.trigger_json,v.zone FROM schedules s JOIN schedule_versions v ON v.schedule=s.id AND v.version=s.version WHERE s.id=? AND v.goal IS NOT NULL")
        .bind(id).fetch_one(conn).await?;
    let trigger: Trigger = serde_json::from_str(r.get("trigger_json"))?;
    let zone = trigger.zone(r.get("zone"));
    let due: Option<i64> = r.get("next_due");
    Ok(
        json!({"id":id,"owner":r.get::<String,_>("owner"),"name":r.get::<Option<String>,_>("name"),"goal":r.get::<String,_>("goal"),
      "trigger":serde_json::from_str::<Value>(r.get("trigger_json"))?,"timezone":zone,"version":r.get::<i64,_>("version"),"status":r.get::<String,_>("status"),
      "run_count":r.get::<i64,_>("run_count"),"max_runs":r.get::<Option<i64>,_>("max_runs"),"next_due_utc_ms":due,
      "next_run_at":due.map(|due|local(due,zone)).transpose()?}),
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
    if !crate::settings::get().automation.enabled {
        return Err(Refusal::new("automation_disabled", "自动化功能当前未启用").into());
    }
    let source:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM persons WHERE id=?1 AND enabled) OR EXISTS(SELECT 1 FROM main_origins WHERE ref=?1 AND kind='self' AND enabled)")
        .bind(&scope.principal).fetch_one(&mut *conn).await?;
    if !source {
        return Err("an original person or registered SELF is required".into());
    }
    let trigger = task.trigger.as_ref().ok_or("trigger required")?;
    let goal = task
        .goal
        .as_deref()
        .filter(|g| !g.trim().is_empty())
        .ok_or("nonblank goal required")?;
    let name = task.name.clone().or(None);
    let zone = cfg.timezone.as_deref().unwrap_or("Asia/Shanghai");
    let due = trigger.initial(now, zone)?;
    // A SELF group has only the receiver its route names, by the rule replies use: the Bot a switch
    // pinned, or the configured receiver of a group left unpinned. Never inferred from a human.
    let self_origin: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM main_origins WHERE ref=? AND kind='self')")
            .bind(&scope.principal)
            .fetch_one(&mut *conn)
            .await?;
    // A QQ group whose receiver cannot be named is refused here, never left active without one.
    let stage = if self_origin && super::due::qq_group(conn, &scope.entry).await?.is_some() {
        let (stage, _, _) = super::due::group_receiver(conn, &scope.entry)
            .await?
            .ok_or("registered SELF group receiver unavailable")?;
        Some(stage)
    } else {
        None
    };
    let id:i64=sqlx::query_scalar("INSERT INTO schedules(owner,creator_execution,entry,status,next_due,max_runs,self_receiver,created) VALUES(?,?,?,'active',?,?,?,?) RETURNING id")
        .bind(&scope.principal).bind(exec).bind(&scope.entry).bind(due).bind(max_runs(task.max_runs.clone().or(None))?).bind(stage).bind(now).fetch_one(&mut *conn).await?;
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
        return Err("该任务已经结束，不能更新".into());
    }
    let zone = current["timezone"]
        .as_str()
        .ok_or("missing schedule timezone")?;
    let prior: Trigger = serde_json::from_value(current["trigger"].clone())?;
    let trigger = task.trigger.clone().ok_or("trigger required")?;
    let goal = task
        .goal
        .clone()
        .filter(|g| !g.trim().is_empty())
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
    let mut result = definition(conn, id).await?;
    result["confirmation"] = json!("persisted");
    Ok(result)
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
    let items:Vec<_>=rows.iter().take(limit as usize).map(|r|json!({"id":r.get::<i64,_>("id"),"name":label(r.get("id"),r.get("name")),"status":r.get::<String,_>("status"),"next_due_utc_ms":r.get::<Option<i64>,_>("next_due")})).collect();
    Ok(
        json!({"schedules":items,"next_cursor":(rows.len()>limit as usize).then(||(i64::from(offset)+limit).to_string())}),
    )
}
pub(crate) async fn history(
    conn: &mut SqliteConnection,
    id: i64,
    limit: Option<i64>,
    cursor: Option<&str>,
) -> Result<Value> {
    let (limit, offset) = page(limit, cursor)?;
    let rows=sqlx::query("SELECT o.*,v.goal,v.name,v.trigger_json,v.zone FROM schedule_occurrences o JOIN schedule_versions v ON v.schedule=o.schedule AND v.version=o.version WHERE o.schedule=? ORDER BY o.id DESC LIMIT ? OFFSET ?")
        .bind(id).bind(limit+1).bind(offset).fetch_all(&mut *conn).await?;
    let more = rows.len() > limit as usize;
    let mut runs = Vec::new();
    for r in rows.into_iter().take(limit as usize) {
        let execution: String = r.try_get("execution")?;
        let work: Option<String> = r.try_get("work")?;
        let trigger: Trigger = serde_json::from_str(r.try_get("trigger_json")?)?;
        let planned: i64 = r.try_get("planned_utc")?;
        let sent = delivery(conn, &execution, work.as_deref()).await?;
        let mut run = json!({"run_id":r.try_get::<i64,_>("id")?,"execution":execution,"version":r.try_get::<i64,_>("version")?,"planned_utc_ms":planned,
            "scheduled_for":local(planned,trigger.zone(r.try_get("zone")?))?,"definition":r.try_get::<Option<String>,_>("goal")?,
            "trigger":trigger,"owner":r.try_get::<String,_>("owner")?,"status":r.try_get::<String,_>("status")?,
            "delivery":sent});
        for (key, value) in [
            ("name", r.try_get("name")?),
            ("work", work),
            ("diagnostic", r.try_get("diagnostic")?),
        ] {
            if let Some(value) = value {
                run[key] = json!(value);
            }
        }
        runs.push(run);
    }
    Ok(json!({"runs":runs,"next_cursor":more.then(||(i64::from(offset)+limit).to_string())}))
}
/// What became of the messages of one run, its Work and that Work's subtasks, from the receipts of their
/// parts. The run's own status stays apart: a run that succeeded can have sent a message nobody confirmed.
async fn delivery(conn: &mut SqliteConnection, exec: &str, work: Option<&str>) -> Result<Value> {
    let parts: Vec<(String, i64)> = sqlx::query_as(
        "WITH RECURSIVE tree(id) AS(SELECT id FROM work_nodes WHERE id=?2
           UNION SELECT w.id FROM work_nodes w JOIN tree t ON w.parent=t.id)
         SELECT state,count(*) FROM social_parts WHERE namespace=?1
           OR namespace IN(SELECT r.execution FROM work_runs r JOIN tree t ON t.id=r.work) GROUP BY state",
    )
    .bind(exec)
    .bind(work)
    .fetch_all(conn)
    .await?;
    let count = |states: &[&str]| -> i64 {
        parts
            .iter()
            .filter(|(state, _)| states.contains(&state.as_str()))
            .map(|(_, count)| count)
            .sum()
    };
    Ok(
        json!({"evidence":if parts.is_empty(){"no_send_recorded"}else{"source_linked_receipts"},
        "confirmed_parts":count(&["confirmed"]),"failed_parts":count(&["failed"]),
        "unconfirmed_parts":count(&["dispatched","unknown"]),"not_sent_parts":count(&["prepared"])}),
    )
}
/// One call. A refusal keeps its own code; anything else wrong with the request is an invalid argument.
pub(crate) async fn action(
    conn: &mut SqliteConnection,
    cfg: &Config,
    scope: &Scope,
    exec: &str,
    request: &Request,
) -> Result<Value> {
    perform(conn, cfg, scope, exec, request)
        .await
        .map_err(|error| {
            if error.is::<Refusal>() || error.is::<sqlx::Error>() {
                error
            } else {
                Refusal::new("invalid_arguments", error.to_string()).into()
            }
        })
}
async fn perform(
    conn: &mut SqliteConnection,
    cfg: &Config,
    scope: &Scope,
    exec: &str,
    request: &Request,
) -> Result<Value> {
    if let Request::Create(task) | Request::Update { task, .. } = request
        && (matches!(task.trigger.as_ref(), Some(Trigger::Cron { .. }))
            || matches!(&task.name,Field::Set(n) if n.trim().is_empty()))
    {
        return Err("invalid schedule trigger or label".into());
    }
    let now = tick()?;
    match request.clone() {
        Request::List { limit, cursor } => list(conn, limit, cursor.as_deref()).await,
        Request::Create(task) => {
            // What a private notice's turn makes is its recipient's; Yuki's own stays hers.
            let recipient = acting::recipient(conn, exec).await?;
            let scope = &Scope {
                principal: recipient.map_or_else(|| scope.principal.clone(), |(person, _)| person),
                entry: scope.entry.clone(),
                work: scope.work.clone(),
                child: scope.child,
            };
            create(conn, cfg, scope, exec, task, now).await
        }
        Request::Get { id } => {
            authorize(conn, scope, exec, id, true).await?;
            definition(conn, id).await
        }
        Request::History { id, limit, cursor } => {
            authorize(conn, scope, exec, id, true).await?;
            history(conn, id, limit, cursor.as_deref()).await
        }
        Request::Update { id, task } => {
            authorize(conn, scope, exec, id, false).await?;
            update(conn, id, exec, task, now).await
        }
        Request::Change { id, action } => {
            authorize(conn, scope, exec, id, false).await?;
            let changed = state_change(conn, id, action, now).await?;
            let mut result = json!({"id":id,"changed":changed});
            if changed && action == Action::RunNow {
                result["status"] = json!("queued");
            }
            Ok(result)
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

#[cfg(test)]
mod receiver_tests {
    //! r2 B4: a SELF schedule in a configured group that a switch reopened without a pin routes by the
    //! group's configuration, at creation and when it falls due, by the rule replies use.
    use super::*;
    use sqlx::Connection;
    use std::sync::atomic::{AtomicU64, Ordering};

    static NEXT: AtomicU64 = AtomicU64::new(0);

    struct Data(std::path::PathBuf);
    impl Drop for Data {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    async fn database() -> (Data, SqliteConnection) {
        let data = Data(std::env::temp_dir().join(format!(
            "yuki-schedule-receiver-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::SeqCst)
        )));
        std::fs::create_dir_all(&data.0).unwrap();
        crate::store::bootstrap(&data.0).await.unwrap();
        let conn = SqliteConnection::connect_with(
            &sqlx::sqlite::SqliteConnectOptions::new().filename(data.0.join("core.sqlite")),
        )
        .await
        .unwrap();
        (data, conn)
    }

    #[tokio::test]
    async fn a_self_schedule_in_a_reopened_configured_group_routes_by_configuration() {
        let (_data, mut conn) = database().await;
        // Bot a is the group's configured receiver; a disable and enable by a left it unpinned.
        sqlx::raw_sql(
            "INSERT INTO accounts(id,platform,namespace,native) VALUES('bot-a','qq','compact','100'),('bot-b','qq','compact','101');
             INSERT INTO assignments(id,account_id,kind,status,first_observed) VALUES('a','bot-a','self','active',0),('b','bot-b','self','active',0);
             INSERT INTO entries(id,scope,space) VALUES('group','group','[\"qq\",\"compact\",\"700\"]');
             INSERT INTO participation_qq_receivers VALUES('a'),('b');
             INSERT INTO participation_qq_groups VALUES('compact','700','a',1);
             INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES('compact','700',NULL,1,2);
             INSERT INTO main_origins(ref,kind,conversation) VALUES('self-origin','self','group');
             INSERT INTO executions(id,origin,state) VALUES('creator','self-origin','running');",
        )
        .execute(&mut conn)
        .await
        .unwrap();
        let cfg: Config = serde_json::from_value(json!({"endpoint":"http://127.0.0.1:9",
            "model":"fixture","name":"Yuki","merge_ms":1,"root_slots":1,"max_input_units":1000,"max_output":128}))
        .unwrap();
        let scope = Scope {
            principal: "self-origin".into(),
            entry: "group".into(),
            work: None,
            child: false,
        };
        let task = Task {
            goal: Some("report".into()),
            trigger: Some(Trigger::After { seconds: 60 }),
            ..Default::default()
        };
        create(&mut conn, &cfg, &scope, "creator", task, 1_700_000_000_000)
            .await
            .unwrap();
        let (id, receiver): (i64, Option<String>) =
            sqlx::query_as("SELECT id,self_receiver FROM schedules")
                .fetch_one(&mut conn)
                .await
                .unwrap();
        assert_eq!(
            receiver.as_deref(),
            Some("a"),
            "the schedule kept no receiver for its reopened configured group"
        );
        sqlx::raw_sql(&format!(
            "BEGIN;
             INSERT INTO main_origins(ref,kind,conversation) VALUES('run-origin','schedule','group');
             INSERT INTO schedule_occurrences(schedule,version,planned_utc,execution,owner,entry,status,profile)
             VALUES({id},1,1,'due','self-origin','group','running','fixture');
             INSERT INTO executions(id,origin,state,source_occurrence)
             VALUES('due','run-origin','running',(SELECT id FROM schedule_occurrences WHERE execution='due'));
             INSERT INTO main_windows VALUES('group',1);
             INSERT INTO main_turns(execution,conversation,window,ready_after) VALUES('due','group',1,0);
             COMMIT;"
        ))
        .execute(&mut conn)
        .await
        .unwrap();
        let route = super::super::due::self_group_route(&mut conn, "due")
            .await
            .expect("a due schedule in the reopened group has its configured receiver")
            .expect("a SELF group route");
        assert_eq!((route.stage.as_str(), route.target), ("a", 700));
        sqlx::query("UPDATE recovered_groups SET enabled=0,revision=3")
            .execute(&mut conn)
            .await
            .unwrap();
        assert!(
            super::super::due::self_group_route(&mut conn, "due")
                .await
                .is_err(),
            "a due schedule sent to its closed group"
        );
        sqlx::query("UPDATE recovered_groups SET enabled=1,stage='b',revision=4")
            .execute(&mut conn)
            .await
            .unwrap();
        assert!(
            super::super::due::self_group_route(&mut conn, "due")
                .await
                .is_err(),
            "a due schedule sent through a Bot the group no longer routes to it"
        );
    }

    /// Two Bots of namespace `compact`; `a` is the configured receiver of group 700. The SELF origin
    /// creates its schedule in the group entry `space`.
    async fn self_schedule(space: &str) -> (Data, SqliteConnection, Result<Value>) {
        let (data, mut conn) = database().await;
        sqlx::query("INSERT INTO entries(id,scope,space) VALUES('group','group',?)")
            .bind(space)
            .execute(&mut conn)
            .await
            .unwrap();
        sqlx::raw_sql(
            "INSERT INTO accounts(id,platform,namespace,native) VALUES('bot-a','qq','compact','100'),('bot-b','qq','compact','101');
             INSERT INTO assignments(id,account_id,kind,status,first_observed) VALUES('a','bot-a','self','active',0),('b','bot-b','self','active',0);
             INSERT INTO participation_qq_receivers VALUES('a'),('b');
             INSERT INTO participation_qq_groups VALUES('compact','700','a',1);
             INSERT INTO main_origins(ref,kind,conversation) VALUES('self-origin','self','group');
             INSERT INTO executions(id,origin,state) VALUES('creator','self-origin','running');",
        )
        .execute(&mut conn)
        .await
        .unwrap();
        let cfg: Config = serde_json::from_value(json!({"endpoint":"http://127.0.0.1:9",
            "model":"fixture","name":"Yuki","merge_ms":1,"root_slots":1,"max_input_units":1000,"max_output":128}))
        .unwrap();
        let scope = Scope {
            principal: "self-origin".into(),
            entry: "group".into(),
            work: None,
            child: false,
        };
        let task = Task {
            goal: Some("report".into()),
            trigger: Some(Trigger::After { seconds: 60 }),
            ..Default::default()
        };
        let created = create(&mut conn, &cfg, &scope, "creator", task, 1_700_000_000_000).await;
        (data, conn, created)
    }

    #[tokio::test]
    async fn a_completed_one_shot_cannot_be_resumed_and_preflight_does_not_spend_its_cap()
    -> Result<()> {
        for denied in [false, true] {
            let (_data, mut conn, created) = self_schedule("700").await;
            let id = created?["id"].as_i64().unwrap();
            let state = if denied { "held" } else { "completed" };
            let diagnostic = if denied {
                "original_schedule_authority_denied"
            } else {
                ""
            };
            sqlx::raw_sql(&format!("BEGIN;
                UPDATE schedules SET max_runs=2,status='paused';
                INSERT INTO main_origins(ref,kind,conversation) VALUES('run-origin','schedule','group');
                INSERT INTO schedule_occurrences(schedule,version,planned_utc,execution,owner,entry,status,profile)
                  SELECT id,version,next_due,'due','self-origin','group','running','fixture' FROM schedules;
                INSERT INTO executions(id,origin,state,source_occurrence)
                  SELECT 'due','run-origin','{state}',id FROM schedule_occurrences;
                INSERT INTO main_windows VALUES('group',1);
                INSERT INTO main_turns(execution,conversation,window,ready_after,diagnostic)
                  VALUES('due','group',1,0,'{diagnostic}');
                COMMIT;")).execute(&mut conn).await?;
            let cfg: Config = serde_json::from_value(json!({"endpoint":"http://127.0.0.1:9",
                "model":"fixture","name":"Yuki","merge_ms":1,"root_slots":1,"max_input_units":1000,"max_output":128}))?;
            let now = 1_700_000_070_000;
            super::super::due::reconcile(&mut conn, &cfg, id, now).await?;
            let saved = definition(&mut conn, id).await?;
            if denied {
                assert_eq!(saved["run_count"], 0);
                // Paused by a person, it stays so (upstream automation/repository.py finish_run).
                assert_eq!(saved["status"], "paused");
            } else {
                assert_eq!(saved["run_count"], 1);
                assert_eq!(saved["status"], "completed");
                assert!(!state_change(&mut conn, id, Action::Resume, now).await?);
                assert!(!state_change(&mut conn, id, Action::RunNow, now).await?);
            }
        }
        Ok(())
    }

    /// r3 B4: a group an older version stored under its bare value names the same group: its SELF
    /// schedule keeps the configured receiver.
    #[tokio::test]
    async fn a_self_schedule_in_a_group_stored_under_its_bare_value_keeps_its_receiver() {
        let (_data, mut conn, created) = self_schedule("700").await;
        created.expect("a SELF schedule in the bare group was refused");
        let receiver: Option<String> = sqlx::query_scalar("SELECT self_receiver FROM schedules")
            .fetch_one(&mut conn)
            .await
            .unwrap();
        assert_eq!(
            receiver.as_deref(),
            Some("a"),
            "the schedule kept no receiver for the group stored under its bare value"
        );
    }

    /// r3 B4: a QQ group with no receiver to name refuses the SELF schedule at creation; none is left
    /// active without a receiver.
    #[tokio::test]
    async fn a_self_schedule_whose_receiver_cannot_be_resolved_is_refused() {
        let (_data, mut conn, created) = self_schedule(r#"["qq","compact","799"]"#).await;
        let left: Vec<(String, Option<String>)> =
            sqlx::query_as("SELECT status,self_receiver FROM schedules")
                .fetch_all(&mut conn)
                .await
                .unwrap();
        assert!(
            created.is_err() && left.is_empty(),
            "a SELF schedule with no receiver was created: {left:?}"
        );
    }
}
