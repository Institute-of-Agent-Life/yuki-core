use super::clock::Trigger;
use crate::{
    Result,
    identity::new_id,
    runtime::{execution, main::Config},
};
use chrono::{DateTime, Datelike, FixedOffset, Utc};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection, SqlitePool};

/// Schedules with an occurrence to settle, and, where tasks may start, one that is due.
pub async fn ready(pool: &SqlitePool, now: i64, start: bool) -> Result<Vec<i64>> {
    let stopped = crate::runtime::main::watchdog::stopped_work("x.work_id");
    Ok(sqlx::query_scalar(&format!("SELECT id FROM (
      SELECT s.id, s.next_due AS due FROM schedules s WHERE ?2 AND s.status='active' AND s.next_due<=?1 AND NOT EXISTS(SELECT 1 FROM schedule_occurrences o WHERE o.schedule=s.id AND o.status='running')
      UNION ALL SELECT o.schedule,o.planned_utc FROM schedule_occurrences o JOIN executions x ON x.id=o.execution LEFT JOIN work_nodes w ON w.id=x.work_id
      WHERE o.status='running' AND ((x.work_id IS NOT NULL AND o.work IS NULL) OR
        (x.work_id IS NULL AND (x.state IN('completed','held') OR x.cancelled)) OR w.status IN('completed','failed','cancelled') OR {stopped}))
      ORDER BY due,id LIMIT 32")).bind(now).bind(start).fetch_all(pool).await?)
}

/// How a run without a Work ended that is held. What the authority check refused before anything was sent is
/// `blocked`: nothing ran. An answered or refused request, or a limit, is a known error: `failed`. Whatever cut
/// the run off, a lost process or an error of its own, leaves its outcome `uncertain`. None of them runs again.
fn held(diagnostic: &str, lost: bool) -> &'static str {
    match diagnostic {
        DENIED => "blocked",
        "unknown" | "dispatched" if lost => "uncertain",
        "unknown"
        | "dispatched"
        | "rejected"
        | "response_held"
        | "validation_failed"
        | "native_search_unanswered"
        | "model_capability_unavailable"
        | "model_route_unreachable"
        | "model_request_capacity"
        | "media_request_budget_exceeded"
        | "segment_budget"
        | "compact_admin_required" => "failed",
        _ => "uncertain",
    }
}
const DENIED: &str = "original_schedule_authority_denied";

/// The last request of a run left this process and nothing came back, not even a failure to read.
const LOST: &str = "SELECT coalesce((SELECT p.state IN('unknown','dispatched') AND coalesce(p.diagnostic,'interrupted') IN('interrupted','cut')
  FROM model_attempts p JOIN model_requests r ON r.id=p.logical JOIN activations a ON a.id=r.activation
  WHERE a.execution=? ORDER BY r.ordinal DESC,p.ordinal DESC LIMIT 1),0)";
async fn stopped(conn: &mut SqliteConnection, work: Option<&str>) -> Result<bool> {
    match work {
        Some(work) => crate::runtime::main::watchdog::stopped(conn, work).await,
        None => Ok(false),
    }
}

async fn settle(conn: &mut SqliteConnection, id: i64, now: i64) -> Result<bool> {
    let Some(o)=sqlx::query("SELECT o.*,x.state,x.cancelled,x.work_id,w.status AS work_state,t.diagnostic AS turn_diagnostic
     FROM schedule_occurrences o JOIN executions x ON x.id=o.execution JOIN main_turns t ON t.execution=x.id LEFT JOIN work_nodes w ON w.id=x.work_id
     WHERE o.schedule=? AND o.status='running'").bind(id).fetch_optional(&mut *conn).await? else{return Ok(false)};
    let work: Option<String> = o.try_get("work_id")?;
    if work.is_some() && o.try_get::<Option<String>, _>("work")?.is_none() {
        sqlx::query("UPDATE schedule_occurrences SET work=? WHERE id=?")
            .bind(&work)
            .bind(o.get::<i64, _>("id"))
            .execute(&mut *conn)
            .await?;
    }
    let diagnostic: Option<String> = o.try_get("turn_diagnostic")?;
    let state = if let Some(w) = o.try_get::<Option<String>, _>("work_state")? {
        match w.as_str() {
            "completed" => "succeeded",
            "failed" => "failed",
            "cancelled" => "cancelled",
            // An error stopped the Work: this run is over, and whoever resumes the Work begins no new run.
            _ if stopped(conn, work.as_deref()).await? => "failed",
            _ => return Ok(true),
        }
    } else if o.try_get::<bool, _>("cancelled")? {
        "cancelled"
    } else {
        match o.get::<String, _>("state").as_str() {
            "completed" => "succeeded",
            "held" => {
                let lost: bool = sqlx::query_scalar(LOST)
                    .bind(o.try_get::<&str, _>("execution")?)
                    .fetch_one(&mut *conn)
                    .await?;
                held(diagnostic.as_deref().unwrap_or_default(), lost)
            }
            _ => return Ok(true),
        }
    };
    let planned: i64 = o.try_get("planned_utc")?;
    sqlx::query("UPDATE schedule_occurrences SET status=?,diagnostic=? WHERE id=?")
        .bind(state)
        .bind(&diagnostic)
        .bind(o.get::<i64, _>("id"))
        .execute(&mut *conn)
        .await?;
    // Reader 18 counts every terminal transition, including a refusal
    // before dispatch. Undo just that transition in the same owner transaction.
    if state == "blocked" {
        sqlx::query("UPDATE schedules SET run_count=run_count-1 WHERE id=? AND run_count>0")
            .bind(id)
            .execute(&mut *conn)
            .await?;
    }
    let s=sqlx::query("SELECT s.*,v.trigger_json,v.zone FROM schedules s JOIN schedule_versions v ON v.schedule=s.id AND v.version=s.version WHERE s.id=?")
        .bind(id).fetch_one(&mut *conn).await?;
    let status: String = s.try_get("status")?;
    if matches!(status.as_str(), "cancelled" | "completed") {
        return Ok(true);
    }
    let capped = s
        .try_get::<Option<i64>, _>("max_runs")?
        .is_some_and(|cap| s.get::<i64, _>("run_count") >= cap);
    if capped {
        sqlx::query("UPDATE schedules SET status='completed',next_due=NULL WHERE id=?")
            .bind(id)
            .execute(conn)
            .await?;
    } else if s.try_get::<Option<i64>, _>("next_due")? == Some(planned) {
        let rule: Trigger = serde_json::from_str(s.get("trigger_json"))?;
        let due = rule.after_completion(planned, now, s.get("zone"))?;
        let next_status = if due.is_none() && state == "succeeded" {
            // Nothing is left to pause or resume.
            "completed"
        } else if status == "paused" {
            "paused"
        } else if state == "blocked" {
            "blocked"
        } else if due.is_none() {
            "failed"
        } else {
            "active"
        };
        sqlx::query("UPDATE schedules SET next_due=?,status=? WHERE id=?")
            .bind(due)
            .bind(next_status)
            .bind(id)
            .execute(conn)
            .await?;
    }
    Ok(true)
}

/// All writes below belong to the same owner transaction. The original schedule owns
/// a fresh root budget. Only an explicit later Work acceptance binds this occurrence.
pub async fn reconcile(conn: &mut SqliteConnection, cfg: &Config, id: i64, now: i64) -> Result<()> {
    if settle(conn, id, now).await? {
        return Ok(());
    }
    let Some(s)=sqlx::query("SELECT s.*,v.goal FROM schedules s JOIN schedule_versions v ON v.schedule=s.id AND v.version=s.version WHERE s.id=? AND s.status='active' AND s.next_due<=? AND v.goal IS NOT NULL AND (s.max_runs IS NULL OR s.run_count<s.max_runs)")
        .bind(id).bind(now).fetch_optional(&mut *conn).await? else{return Ok(())};
    let planned: i64 = s.try_get("next_due")?;
    let version: i64 = s.try_get("version")?;
    let entry: String = s.try_get("entry")?;
    let owner: String = s.try_get("owner")?;
    let creator: String = s.try_get("creator_execution")?;
    let origin = format!("schedule-occurrence:{id}:{planned}");
    let exec = new_id(conn).await?;
    sqlx::query("INSERT INTO main_origins(ref,kind,conversation,parent) VALUES(?,'schedule',?,?)")
        .bind(&origin)
        .bind(&entry)
        .bind(&creator)
        .execute(&mut *conn)
        .await?;
    let occurrence:i64=sqlx::query_scalar("INSERT INTO schedule_occurrences(schedule,version,planned_utc,execution,owner,entry,status,profile) VALUES(?,?,?,?,?,?,'running',?) RETURNING id")
        .bind(id).bind(version).bind(planned).bind(&exec).bind(&owner).bind(&entry).bind(serde_json::to_string(cfg)?).fetch_one(&mut *conn).await?;
    sqlx::query(
        "INSERT INTO executions(id,state,origin,source_occurrence) VALUES(?,'pending',?,?)",
    )
    .bind(&exec)
    .bind(&origin)
    .bind(occurrence)
    .execute(&mut *conn)
    .await?;
    let window = crate::runtime::main::window(conn, &entry).await?;
    let told = activation(conn, occurrence, now).await?;
    let input = json!({"text":s.get::<String,_>("goal"),"context":[told]});
    sqlx::query("INSERT INTO main_turns(execution,conversation,window,origin,occurrence,material,ready_after) VALUES(?,?,?,?,?,?,0)")
        .bind(&exec).bind(&entry).bind(window).bind(&origin).bind(planned.to_string()).bind(input.to_string()).execute(&mut *conn).await?;
    sqlx::query("INSERT INTO main_dependencies SELECT ?,event FROM schedule_sources WHERE schedule=? AND version=?").bind(&exec).bind(id).bind(version).execute(&mut *conn).await?;
    if execution::eligible(conn, &exec).await.is_err() {
        sqlx::query("UPDATE executions SET state='held' WHERE id=?")
            .bind(&exec)
            .execute(&mut *conn)
            .await?;
        sqlx::query("UPDATE main_turns SET diagnostic=? WHERE execution=?")
            .bind(DENIED)
            .bind(&exec)
            .execute(&mut *conn)
            .await?;
    } else {
        execution::root(
            conn,
            &exec,
            cfg.root_slots,
            cfg.max_input_units,
            cfg.root_tool_calls,
        )
        .await?;
    }
    Ok(())
}

/// What the run is told of the schedule it came from (upstream AutomationTaskSource): who made it, where and
/// when, the planned time and that it has come, so that "in an hour" in the request is not waited for again.
async fn activation(conn: &mut SqliteConnection, occurrence: i64, now: i64) -> Result<Value> {
    let run = sqlx::query(
        "SELECT o.schedule,o.version,o.planned_utc,o.owner,o.entry,s.created,EXISTS(SELECT 1 FROM persons WHERE id=o.owner) AS person,
          CASE WHEN e.scope='private' THEN a.platform WHEN json_valid(e.space) THEN json_extract(e.space,'$[0]') END AS platform
         FROM schedule_occurrences o JOIN schedules s ON s.id=o.schedule JOIN entries e ON e.id=o.entry
         LEFT JOIN assignments b ON b.id=e.bot_stage LEFT JOIN accounts a ON a.id=b.account_id WHERE o.id=?",
    )
    .bind(occurrence)
    .fetch_one(conn)
    .await?;
    let owner: String = run.try_get("owner")?;
    let planned: i64 = run.try_get("planned_utc")?;
    let created: Option<i64> = run.try_get("created")?;
    let creator = if run.try_get("person")? {
        json!({"kind":"person","person_id":owner})
    } else {
        json!({"kind":"self","person_id":null})
    };
    Ok(
        json!({"origin":"scheduled_automation","schedule_id":run.try_get::<i64,_>("schedule")?,"occurrence":occurrence,
        "planned_utc_ms":planned,"definition_version":run.try_get::<i64,_>("version")?,"owner":owner,"creator":creator,
        "source":{"conversation_id":run.try_get::<String,_>("entry")?,"platform":run.try_get::<Option<String>,_>("platform")?},
        "created_at":created.map(instant).transpose()?,"scheduled_for":instant(planned)?,"current_time":clock(now)?,
        "instruction":"本次安排已经到期，继续完成这次发生尚未完成的工作；原话中的相对时间属于原安排。"}),
    )
}
/// The same, for a later run of the Work that occurrence opened.
pub(crate) async fn resumed(
    conn: &mut SqliteConnection,
    work: &str,
    now: i64,
) -> Result<Option<Value>> {
    let occurrence: Option<i64> = sqlx::query_scalar(
        "SELECT o.id FROM schedule_occurrences o JOIN executions x ON x.id=o.execution WHERE x.work_id=?",
    )
    .bind(work)
    .fetch_optional(&mut *conn)
    .await?;
    match occurrence {
        Some(occurrence) => Ok(Some(activation(conn, occurrence, now).await?)),
        None => Ok(None),
    }
}
fn instant(millis: i64) -> Result<String> {
    Ok(DateTime::<Utc>::from_timestamp_millis(millis)
        .ok_or("invalid instant")?
        .to_rfc3339())
}
/// The wall clock as upstream's runtime context writes it.
fn clock(now: i64) -> Result<String> {
    let zone = FixedOffset::east_opt(8 * 3600).ok_or("invalid offset")?;
    let wall = DateTime::<Utc>::from_timestamp_millis(now)
        .ok_or("invalid instant")?
        .with_timezone(&zone);
    let day =
        ["一", "二", "三", "四", "五", "六", "日"][wall.weekday().num_days_from_monday() as usize];
    Ok(format!(
        "{} 星期{day} (UTC+8)",
        wall.format("%Y-%m-%d %H:%M:%S")
    ))
}

/// The QQ group a group entry names, however it was spelled. An older bare value names a group of
/// the namespace the configured QQ receivers share.
pub(crate) async fn qq_group(
    conn: &mut SqliteConnection,
    entry: &str,
) -> Result<Option<crate::ingress::group_recovery::Group>> {
    let space: Option<String> =
        sqlx::query_scalar("SELECT space FROM entries WHERE id=? AND scope='group'")
            .bind(entry)
            .fetch_optional(&mut *conn)
            .await?
            .flatten();
    let Some(space) = space else {
        return Ok(None);
    };
    let namespaces: Vec<String> = sqlx::query_scalar(
        "SELECT DISTINCT a.namespace FROM participation_qq_receivers r JOIN assignments s ON s.id=r.stage
         JOIN accounts a ON a.id=s.account_id AND a.platform='qq'",
    )
    .fetch_all(&mut *conn)
    .await?;
    let namespace = match namespaces.as_slice() {
        [namespace] => namespace.as_str(),
        _ => "",
    };
    crate::ingress::group_recovery::Group::parse(&space, "qq", namespace)
}

/// The receiver a QQ group entry's route names now, by the rule replies use: the Bot a switch pinned,
/// or the configured receiver of a group no switch pinned, while it is an active SELF. None while the
/// group is closed or has no such receiver. Also the route's revision and the native group.
pub(crate) async fn group_receiver(
    conn: &mut SqliteConnection,
    entry: &str,
) -> Result<Option<(String, i64, i64)>> {
    let Some(group) = qq_group(conn, entry).await? else {
        return Ok(None);
    };
    let Some((stage, revision, true)) =
        crate::host::participation::qq_route(conn, &group.namespace, &group.native).await?
    else {
        return Ok(None);
    };
    let live: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM assignments WHERE id=? AND status='active' AND kind='self')",
    )
    .bind(&stage)
    .fetch_one(&mut *conn)
    .await?;
    if !live {
        return Ok(None);
    }
    Ok(Some((stage, revision, group.id()?)))
}

/// The private chat of a schedule that a notice's turn or a wake made there, for a run of it. It asks for the person
/// the chat is with as they are now, not for the grant, the route or the window of what made it (upstream
/// `require_counterpart`). None is any other run.
async fn private_scene(
    conn: &mut SqliteConnection,
    exec: &str,
) -> Result<Option<(crate::social::send::Route, bool)>> {
    let found = sqlx::query(
        "WITH RECURSIVE family(id) AS(SELECT ?1 UNION SELECT o.parent FROM family f JOIN executions x ON x.id=f.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL)
         SELECT s.entry,e.bot_stage,e.actor_stage,human.native,bot.platform,t.window,coalesce(w.generation,1) AS generation,
           root.id AS person,mine.status='active' AND theirs.status='active' AND e.closed_at IS NULL AS open
         FROM family f JOIN executions x ON x.id=f.id JOIN schedule_occurrences so ON so.id=x.source_occurrence
         JOIN schedules s ON s.id=so.schedule JOIN entries e ON e.id=s.entry AND e.scope='private'
         JOIN assignments mine ON mine.id=e.bot_stage JOIN accounts bot ON bot.id=mine.account_id
         JOIN assignments theirs ON theirs.id=e.actor_stage JOIN accounts human ON human.id=theirs.account_id
         JOIN persons p ON p.id=theirs.original_person JOIN persons root ON root.id=coalesce(p.current_root,p.id)
         JOIN main_turns t ON t.execution=?1 LEFT JOIN main_windows w ON w.conversation=e.id
         WHERE EXISTS(SELECT 1 FROM family a JOIN executions y ON y.id=a.id WHERE y.origin LIKE 'notification:%' OR y.origin LIKE 'wakeup:%')
         LIMIT 1",
    )
    .bind(exec)
    .fetch_optional(&mut *conn)
    .await?;
    let Some(found) = found else {
        return Ok(None);
    };
    let acts = crate::runtime::acting::person(conn, exec).await?;
    if !found.try_get::<bool, _>("open")?
        || acts.map(|person| person.root) != Some(found.try_get("person")?)
    {
        return Err("original schedule scene changed".into());
    }
    if found.try_get::<&str, _>("platform")? != "qq" {
        return Ok(None);
    }
    let window = found.try_get("window")?;
    let route = crate::social::send::Route {
        entry: found.try_get("entry")?,
        stage: found.try_get("bot_stage")?,
        target: found.try_get::<&str, _>("native")?.parse()?,
        private_stage: Some(found.try_get("actor_stage")?),
        group: false,
        window,
        revision: None,
    };
    Ok(Some((
        route,
        window == found.try_get::<i64, _>("generation")?,
    )))
}
pub(crate) async fn authorize(conn: &mut SqliteConnection, exec: &str) -> Result<()> {
    private_scene(conn, exec).await.map(|_| ())
}
pub(crate) async fn private_route(
    conn: &mut SqliteConnection,
    exec: &str,
) -> Result<Option<crate::social::send::Route>> {
    match private_scene(conn, exec).await? {
        Some((_, false)) => Err("original conversation generation changed".into()),
        found => Ok(found.map(|(route, _)| route)),
    }
}

/// A scheduled SELF can use its own registered group receiver even without a human
/// event in the execution ancestry. Its original entry, receiver and window must agree, and the
/// receiver kept at creation must still be the one the group's route names.
pub async fn self_group_route(
    conn: &mut SqliteConnection,
    exec: &str,
) -> Result<Option<crate::social::send::Route>> {
    let row=sqlx::query("WITH RECURSIVE family(id) AS(SELECT ?1 UNION SELECT o.parent FROM family f JOIN executions x ON x.id=f.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL)
        SELECT s.entry,s.self_receiver,t.window,m.generation
        FROM family f JOIN executions x ON x.id=f.id JOIN schedule_occurrences so ON so.id=x.source_occurrence
        JOIN schedules s ON s.id=so.schedule JOIN main_origins own ON own.ref=s.owner AND own.kind='self'
        JOIN entries e ON e.id=s.entry AND e.scope='group' JOIN main_turns t ON t.execution=?1 JOIN main_windows m ON m.conversation=e.id
        LIMIT 1").bind(exec).fetch_optional(&mut *conn).await?;
    let Some(r) = row else { return Ok(None) };
    let pinned: Option<String> = r.try_get("self_receiver")?;
    let entry: String = r.try_get("entry")?;
    if qq_group(conn, &entry).await?.is_none() {
        return Ok(None);
    }
    let current = group_receiver(conn, &entry).await?;
    let Some((stage, revision, target)) =
        current.filter(|(stage, _, _)| pinned.as_ref() == Some(stage))
    else {
        return Err("registered SELF group receiver unavailable".into());
    };
    if r.get::<i64, _>("window") != r.get::<i64, _>("generation") {
        return Err("registered SELF group receiver unavailable".into());
    }
    Ok(Some(crate::social::send::Route {
        entry,
        stage,
        target,
        private_stage: None,
        group: true,
        window: r.get("window"),
        revision: Some(revision),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_known_error_failed_and_a_run_cut_off_is_uncertain() {
        for (diagnostic, lost, status) in [
            (DENIED, false, "blocked"),
            ("rejected", false, "failed"),
            ("response_held", false, "failed"),
            ("unknown", false, "failed"),
            ("unknown", true, "uncertain"),
            ("runner_failed", false, "uncertain"),
            ("window_reset", false, "uncertain"),
        ] {
            assert_eq!(held(diagnostic, lost), status, "{diagnostic} {lost}");
        }
    }
}
