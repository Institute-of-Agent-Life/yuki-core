//! Only an opt-in private route may receive a watchdog report. Discovery
//! reads the database without a model request. Admission and each subsequent
//! dispatch recheck that the same occurrence still belongs to this audience.
use super::{Action, Config, domain};
use crate::{
    Result,
    identity::new_id,
    social::{
        content::{Canonical, Stored, stored_target},
        send::Route,
    },
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection, SqlitePool};

pub(super) async fn configure(
    db: &mut SqliteConnection,
    person: &str,
    entry: Option<&str>,
) -> Result<Value> {
    let Some(entry) = entry else {
        sqlx::query("UPDATE proactive_routes SET enabled=0 WHERE person=?")
            .bind(person)
            .execute(db)
            .await?;
        return Ok(json!({"person":person,"enabled":false}));
    };
    let available: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM proactive_destinations WHERE person=? AND entry=?)",
    )
    .bind(person)
    .bind(entry)
    .fetch_one(&mut *db)
    .await?;
    if !available {
        return Err("active private receiver required".into());
    }
    let revision = new_id(db).await?;
    sqlx::query(
        "INSERT INTO proactive_routes(person,entry,revision,enabled) VALUES(?,?,?,1)
        ON CONFLICT(person) DO UPDATE SET entry=excluded.entry,revision=excluded.revision,enabled=1
        WHERE entry<>excluded.entry OR enabled=0",
    )
    .bind(person)
    .bind(entry)
    .bind(revision)
    .execute(db)
    .await?;
    Ok(json!({"person":person,"entry":entry,"enabled":true}))
}

/// Two people become one, and so do the places they are written to of Yuki's own accord. The person who stays keeps
/// a place they paused or can still be reached at; otherwise they get the other one's, if that is open and works.
/// A Bot of the QQ gateway that is not connected reaches nobody.
pub(crate) async fn merge(db: &mut SqliteConnection, source: &str, target: &str) -> Result<()> {
    // Whose a route is, where it leads, whether it is on, and whether either of them is reached there now.
    type Kept = (String, String, bool, bool);
    let routes: Vec<Kept> = sqlx::query_as(
        "SELECT r.person,r.entry,r.enabled,EXISTS(SELECT 1 FROM entries e
           JOIN assignments a ON a.id=e.actor_stage AND a.kind='person' AND a.status='active'
           JOIN assignments b ON b.id=e.bot_stage AND b.kind='self' AND b.status='active'
           JOIN persons p ON p.id=a.original_person
           JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled AND root.id IN(?1,?2)
           WHERE e.id=r.entry AND e.scope='private' AND e.closed_at IS NULL
             AND (b.id IN(SELECT stage FROM qq_connections) OR b.id NOT IN(SELECT stage FROM participation_qq_receivers)))
         FROM proactive_routes r WHERE r.person IN(?1,?2)",
    )
    .bind(source)
    .bind(target)
    .fetch_all(&mut *db)
    .await?;
    let of = |person: &str| routes.iter().find(|route| route.0 == person);
    let kept = of(target).is_some_and(|route| !route.2 || route.3);
    let open: bool = sqlx::query_scalar("SELECT enabled FROM persons WHERE id=?")
        .bind(target)
        .fetch_one(&mut *db)
        .await?;
    let inherited = of(source).filter(|route| !kept && open && route.2 && route.3);
    if let Some(route) = inherited {
        let revision = new_id(db).await?;
        sqlx::query(
            "INSERT INTO proactive_routes(person,entry,revision,enabled) VALUES(?,?,?,1)
             ON CONFLICT(person) DO UPDATE SET entry=excluded.entry,revision=excluded.revision,enabled=1",
        )
        .bind(target)
        .bind(&route.1)
        .bind(revision)
        .execute(&mut *db)
        .await?;
    }
    let lapsed = !kept && inherited.is_none();
    sqlx::query("DELETE FROM proactive_routes WHERE person=?1 OR (?3 AND person=?2)")
        .bind(source)
        .bind(target)
        .bind(lapsed)
        .execute(db)
        .await?;
    Ok(())
}

/// Reports to a person after this time keep the next one back.
fn quiet_since() -> Result<i64> {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)?
        .as_millis();
    Ok(match crate::settings::get().work.watchdog_pause {
        Some(pause) => i64::try_from(now)? - pause,
        None => i64::MAX,
    })
}

pub(super) async fn discover(pool: &SqlitePool) -> Result<Vec<(String, String)>> {
    Ok(sqlx::query_as("SELECT c.failure,c.person FROM watchdog_candidates c
        WHERE NOT EXISTS(SELECT 1 FROM watchdog_reports r WHERE r.failure=c.failure AND r.recipient=c.person)
        AND NOT EXISTS(SELECT 1 FROM watchdog_reports r WHERE r.recipient=c.person AND r.reported_at>?)
        ORDER BY c.failure,c.person LIMIT 32").bind(quiet_since()?).fetch_all(pool).await?)
}

pub(super) async fn admit(
    db: &mut SqliteConnection,
    cfg: &Config,
    failure: &str,
    person: &str,
) -> Result<Value> {
    let candidate = sqlx::query(
        "SELECT entry,revision,category FROM watchdog_candidates c
        WHERE c.failure=? AND c.person=? AND NOT EXISTS(
        SELECT 1 FROM watchdog_reports r WHERE r.failure=c.failure AND r.recipient=c.person)
        AND NOT EXISTS(SELECT 1 FROM watchdog_reports r WHERE r.recipient=c.person AND r.reported_at>?)",
    )
    .bind(failure)
    .bind(person)
    .bind(quiet_since()?)
    .fetch_optional(&mut *db)
    .await?;
    let Some(candidate) = candidate else {
        return Ok(Value::Null);
    };
    let entry: String = candidate.try_get("entry")?;
    let category: &str = candidate.try_get("category")?;
    let origin = format!("proactive:{}", new_id(db).await?);
    sqlx::query("INSERT INTO main_origins(ref,kind,conversation) VALUES(?,'self',?)")
        .bind(&origin)
        .bind(entry)
        .execute(&mut *db)
        .await?;
    sqlx::query("INSERT INTO watchdog_reports(origin,failure,recipient,route_revision,category,reported_at) VALUES(?,?,?,?,?,CAST(unixepoch('subsec')*1000 AS INTEGER))")
        .bind(&origin).bind(failure).bind(person).bind(candidate.try_get::<&str,_>("revision")?).bind(category)
        .execute(&mut *db).await?;
    let issue = if category == "model_request_capacity" {
        "任务超过本次请求容量，已暂停。"
    } else {
        "任务因运行异常中止。"
    };
    let body=json!({"text":format!("请只用 send 向当前私聊报告一次：{issue} 不要执行、取消或重试任务。")}).to_string();
    domain::operator(
        db,
        cfg,
        &Action::Trigger {
            id: origin,
            key: "report".into(),
            body,
        },
    )
    .await
}

pub(crate) async fn route(db: &mut SqliteConnection, exec: &str) -> Result<Route> {
    let row = sqlx::query(
        "SELECT c.entry,c.stage,c.actor_stage,c.target,t.window
        FROM executions x JOIN watchdog_reports r ON r.origin=x.origin
        JOIN watchdog_candidates c ON c.failure=r.failure AND c.person=r.recipient
          AND c.revision=r.route_revision AND c.category=r.category
        JOIN main_turns t ON t.execution=x.id AND t.conversation=c.entry
        JOIN main_windows w ON w.conversation=c.entry AND w.generation=t.window
        WHERE x.id=? AND NOT x.cancelled",
    )
    .bind(exec)
    .fetch_optional(db)
    .await?
    .ok_or("proactive_recipient_changed")?;
    Ok(Route {
        entry: row.try_get("entry")?,
        stage: row.try_get("stage")?,
        target: row.try_get::<&str, _>("target")?.parse()?,
        private_stage: Some(row.try_get("actor_stage")?),
        group: false,
        window: row.try_get("window")?,
        revision: None,
    })
}

pub(super) async fn refusal(
    db: &mut SqliteConnection,
    exec: &str,
    name: &str,
    payload: &str,
) -> Result<Option<&'static str>> {
    let denied = match name {
        "send" => {
            let material: Value = serde_json::from_str(payload)?;
            let home = route(db, exec).await?;
            let target = match stored_target(material.get("target"))? {
                None => return Ok(None),
                Some(Stored::Target(target)) => Canonical::resolve(db, target).await?,
                Some(Stored::Canonical(target)) => target,
                Some(Stored::Legacy { .. }) => return Ok(Some("permission_denied")),
            };
            if target.matches(db, &home.entry).await? {
                return Ok(None);
            }
            "permission_denied"
        }
        "read_chat" | "read_result" => return Ok(None),
        "manage_task" | "start_subtask" | "message_task" | "wait" => "work_control_unavailable",
        _ => "report_only_source",
    };
    Ok(Some(denied))
}

#[cfg(test)]
mod tests {
    #[test]
    fn interval_is_independent_of_self() {
        let interval = |value: Option<&str>| {
            let set: Vec<_> = value
                .map(|value| ("WATCHDOG_CHECK_INTERVAL_SECONDS", value))
                .into_iter()
                .collect();
            crate::settings::given(&set).map(|read| read.work.watchdog_interval.as_secs())
        };
        assert_eq!(interval(None).unwrap(), 300);
        assert_eq!(interval(Some("0")).unwrap(), 0);
        assert_eq!(interval(Some("17")).unwrap(), 17);
        assert!(interval(Some("-5")).is_err());
    }
}
