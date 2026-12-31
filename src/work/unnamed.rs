//! A Work the Host admitted has no goal until the model names one. Every place that shows such a
//! Work quotes the message it was opened for beside the empty goal, and never stores it as one.
use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// How much of a goal or a request one line of the prompt carries, and how many steps.
pub(crate) const EXCERPT: usize = 160;
const STEPS: i64 = 8;

/// The message behind a Work without a goal, while it still can be read.
pub(crate) async fn request(conn: &mut SqliteConnection, work: &str) -> Result<Option<String>> {
    let envelope: Option<String> = sqlx::query_scalar(
        "SELECT e.envelope FROM work_nodes w JOIN work_accept_sources a ON a.work=w.id
         JOIN events e ON e.id=a.event WHERE w.id=? AND w.goal=''
         AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)",
    )
    .bind(work)
    .fetch_optional(conn)
    .await?;
    let text = envelope
        .map(|envelope| crate::runtime::main::event_text(&envelope))
        .transpose()?;
    Ok(text.filter(|text| !text.trim().is_empty()))
}

/// The same for a turn that looks at the Work: what it is shown leaves with the message.
pub(super) async fn shown(
    conn: &mut SqliteConnection,
    exec: &str,
    work: &str,
) -> Result<Option<String>> {
    let Some(text) = request(conn, work).await? else {
        return Ok(None);
    };
    sqlx::query(
        "INSERT OR IGNORE INTO quoted_requests SELECT ?,event FROM work_accept_sources WHERE work=?",
    )
    .bind(exec)
    .bind(work)
    .execute(conn)
    .await?;
    Ok(Some(excerpt(&text)))
}

pub(crate) fn excerpt(text: &str) -> String {
    text.chars().take(EXCERPT).collect()
}

/// What a client shows as the title of a Work, and whether it is a goal or only the request.
pub(crate) async fn title(
    conn: &mut SqliteConnection,
    work: &str,
    goal: Option<String>,
) -> Result<(Option<String>, Option<&'static str>)> {
    if goal.as_deref() != Some("") {
        let source = goal.is_some().then_some("goal");
        return Ok((goal, source));
    }
    Ok(match request(conn, work).await? {
        Some(text) => (Some(text), Some("request")),
        None => (goal, None),
    })
}

/// What a Work without a goal is woken with. A request without words is named by its number.
pub(super) async fn instruction(
    conn: &mut SqliteConnection,
    work: &str,
    goal: String,
) -> Result<String> {
    if !goal.is_empty() {
        return Ok(goal);
    }
    if let Some(text) = request(conn, work).await? {
        return Ok(text);
    }
    let event: Option<i64> =
        sqlx::query_scalar("SELECT event FROM work_accept_sources WHERE work=?")
            .bind(work)
            .fetch_optional(conn)
            .await?;
    let event = event.ok_or("a Work without a goal has lost its request")?;
    Ok(format!("完成请求 event:{event}"))
}

const LATEST: &str = "SELECT w.id,w.goal,w.owner_execution,
 CASE WHEN w.status IN('active','need_input','queued')
  AND EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=w.id) THEN 'suspended' ELSE w.status END AS status
 FROM work_nodes w JOIN persons p ON p.id=w.principal JOIN executions owner ON owner.id=w.owner_execution
 LEFT JOIN main_turns t ON t.execution=owner.id
 WHERE w.entry=?1 AND coalesce(p.current_root,p.id)=?2 AND coalesce(t.window,1)=?3
 AND w.parent IS NULL AND w.goal IS NOT NULL AND (NOT ?4 OR w.goal<>'')
 AND NOT EXISTS(SELECT 1 FROM work_delegations d WHERE d.work=w.id)
 AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=owner.source
  OR i.source IN(SELECT event FROM main_dependencies WHERE execution=owner.id))
 ORDER BY w.updated DESC,w.id DESC LIMIT 1";

/// The last thing this person had done here, for a turn that has no Work of its own: the last goal,
/// the last execution when that one named none, and the newest steps of the latter.
pub(super) async fn recent(conn: &mut SqliteConnection, exec: &str) -> Result<Value> {
    let mut found = json!({});
    let scope: Option<(String, i64, String)> = sqlx::query_as(
        "SELECT t.conversation,t.window,coalesce(p.current_root,p.id) FROM main_turns t
         JOIN executions x ON x.id=t.execution LEFT JOIN main_origins k ON k.ref=x.origin
         LEFT JOIN schedule_occurrences o ON o.id=x.source_occurrence
         JOIN persons p ON p.id=coalesce(x.original_actor,o.owner)
         WHERE t.execution=? AND (k.kind IS NULL OR k.kind='schedule')",
    )
    .bind(exec)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((entry, window, person)) = scope else {
        return Ok(found);
    };
    let mut rows = Vec::new();
    for named in [false, true] {
        let Some(row) = sqlx::query(LATEST)
            .bind(&entry)
            .bind(&person)
            .bind(window)
            .bind(named)
            .fetch_optional(&mut *conn)
            .await?
        else {
            continue;
        };
        rows.push((
            row.try_get::<String, _>("id")?,
            row.try_get::<String, _>("goal")?,
            row.try_get::<String, _>("status")?,
            row.try_get::<String, _>("owner_execution")?,
        ));
    }
    let Some(last) = rows.first().map(|row| row.0.clone()) else {
        return Ok(found);
    };
    rows.dedup_by(|a, b| a.0 == b.0);
    for (id, goal, status, owner) in rows {
        // What is quoted here came from that request, so this turn goes with it when it is erased.
        sqlx::query(
            "INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,id FROM events
             WHERE id IN(SELECT source FROM executions WHERE id=?2
             UNION SELECT event FROM main_dependencies WHERE execution=?2)",
        )
        .bind(exec)
        .bind(&owner)
        .execute(&mut *conn)
        .await?;
        let mut item = json!({"work_id":id,"state":status});
        let place = if goal.is_empty() {
            if let Some(text) = shown(conn, exec, &id).await? {
                item["request"] = json!(text);
            }
            "recent_execution"
        } else {
            item["goal_excerpt"] = json!(excerpt(&goal));
            if goal.chars().count() > EXCERPT {
                item["goal_complete"] = json!(false);
            }
            "recent_work"
        };
        if id == last {
            item["recent_steps"] = steps(conn, &id).await?;
        }
        found[place] = item;
    }
    Ok(found)
}

/// The newest calls of a Work by what became of them. Arguments and results stay where they are.
pub(super) async fn steps(conn: &mut SqliteConnection, work: &str) -> Result<Value> {
    let rows: Vec<(String, String, Option<String>)> = sqlx::query_as(
        "SELECT CASE WHEN o.action='external' THEN o.target ELSE o.action END,o.state,o.result
         FROM work_activities a JOIN operations o ON o.namespace=a.execution AND o.operation_id=a.ref
         JOIN model_tool_intents m ON m.execution=o.namespace AND m.operation_id=o.operation_id
         WHERE a.work=? AND a.kind=o.state ORDER BY a.rowid DESC LIMIT ?",
    )
    .bind(work)
    .bind(STEPS)
    .fetch_all(&mut *conn)
    .await?;
    let mut steps = Vec::new();
    for (tool, state, result) in rows {
        let result: Value = result
            .and_then(|text| serde_json::from_str(&text).ok())
            .unwrap_or(Value::Null);
        let ok = state == "confirmed" && result["ok"] != false && result.get("error").is_none();
        let mut step = json!({"tool":tool,"ok":ok});
        if matches!(state.as_str(), "dispatched" | "unknown") {
            step["uncertain"] = json!(true);
        }
        // A command answers with its run, which may have ended since.
        let told = if result["data"].is_object() {
            &result["data"]
        } else {
            &result
        };
        if let Some(status) = told["status"].as_str() {
            step["status"] = json!(status);
        }
        if let Some(run) = told["run_id"].as_str() {
            step["run_id"] = json!(run);
            let ended: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM terminal_work_calls WHERE run=? AND ended IS NOT NULL)",
            )
            .bind(run)
            .fetch_one(&mut *conn)
            .await?;
            if told["pending"] == true && !ended {
                step["pending"] = json!(true);
            }
        }
        // An error is told by its code only: its words may quote what the call was given.
        if let Some(code) = result["error"]
            .as_str()
            .filter(|code| code.bytes().all(|c| c.is_ascii_lowercase() || c == b'_'))
        {
            step["error_code"] = json!(code);
        }
        steps.push(step);
    }
    Ok(json!(steps))
}
