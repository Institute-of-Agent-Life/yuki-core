//! Where a Work sends to from now on, asked for in a turn of its person, and what became of what it had already begun
//! to send (upstream `runtime/work_moves.py` and `runtime/work_reply_receipts.py`).
use super::{client21, credentials};
use crate::{Result, runtime::acting, work::tree::Scope};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

const SCOPE: &str = "移动只改变后续默认投递。下列仅含上个位置可核实的默认发送，不随任务改投。按各段回执说明去向，只有 succeeded 已确认送达。可用 get_tasks(id) 复查。";

/// The person who asks, when this is a message of their own in one of their private conversations and no turn of a Work.
async fn asker(
    db: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
) -> Result<Option<(acting::Person, i64)>> {
    if s.work.is_some() || s.child {
        return Ok(None);
    }
    let source: Option<i64> = sqlx::query_scalar(
        "SELECT e.id FROM executions x JOIN events e ON e.id=x.source AND json_extract(e.envelope,'$.kind')='message' WHERE x.id=?",
    )
    .bind(exec)
    .fetch_optional(&mut *db)
    .await?;
    let (Some(event), Some(person)) = (source, acting::person(db, exec).await?) else {
        return Ok(None);
    };
    let own = destinations(db, &person.root).await?;
    Ok(own
        .iter()
        .any(|one| one["conversation_id"] == s.entry)
        .then_some((person, event)))
}

/// The person's own private conversations.
async fn destinations(db: &mut SqliteConnection, root: &str) -> Result<Vec<Value>> {
    let rows: Vec<(String, String)> = sqlx::query_as(
        "SELECT d.id,c.platform FROM entries d JOIN assignments a ON a.id=d.actor_stage AND a.kind='person' AND a.status='active'
         JOIN accounts c ON c.id=a.account_id JOIN persons p ON p.id=a.original_person
         WHERE d.scope='private' AND d.closed_at IS NULL AND coalesce(p.current_root,p.id)=? ORDER BY d.id",
    )
    .bind(root)
    .fetch_all(db)
    .await?;
    Ok(rows
        .into_iter()
        .map(|(id, platform)| json!({"conversation_id":id,"platform":platform}))
        .collect())
}

/// What a turn reads of a Work it may move: where it sends to now, and where it may be moved.
pub(crate) async fn offered(
    db: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    id: &str,
) -> Result<Option<(Value, Value)>> {
    let Some((person, _)) = asker(db, s, exec).await? else {
        return Ok(None);
    };
    let movable: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM work_nodes n JOIN entries d ON d.id=n.entry AND d.scope='private'
         JOIN persons p ON p.id=n.principal WHERE n.id=? AND n.parent IS NULL AND coalesce(p.current_root,p.id)=?)",
    )
    .bind(id)
    .bind(&person.root)
    .fetch_one(&mut *db)
    .await?;
    if !movable {
        return Ok(None);
    }
    let location = match client21::current_move(db, id).await? {
        Some(moved) => told(db, moved).await?,
        None => Value::Null,
    };
    Ok(Some((
        location,
        json!(destinations(db, &person.root).await?),
    )))
}

/// The scope in which a Work of the person who asks can be read, from another of their private conversations.
pub(crate) async fn elsewhere(
    db: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    id: &str,
) -> Result<Option<Scope>> {
    if offered(db, s, exec, id).await?.is_none() {
        return Ok(None);
    }
    let (principal, entry): (String, String) =
        sqlx::query_as("SELECT principal,entry FROM work_nodes WHERE id=?")
            .bind(id)
            .fetch_one(&mut *db)
            .await?;
    // What the turn makes of it goes when what the Work was made of does.
    sqlx::query(
        "INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?,event FROM work_sources WHERE work=?",
    )
    .bind(exec)
    .bind(id)
    .execute(db)
    .await?;
    Ok(Some(Scope {
        principal,
        entry,
        work: None,
        child: false,
    }))
}

/// Moves a Work for the person whose message this turn answers.
pub(crate) async fn change(
    db: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    id: Option<&str>,
    target: Option<&str>,
    previous: Option<&str>,
) -> Result<Value> {
    let asked = asker(db, s, exec).await?;
    let (Some(id), Some(target), Some((person, event))) = (id, target, asked) else {
        return Err("work_move_requires_personal_request".into());
    };
    for name in [Some(id), Some(target), previous].into_iter().flatten() {
        credentials::uuid(name)?;
    }
    let generation = client21::movable(db, &person.root, id, target, previous).await?;
    let moved = client21::shift(db, id, target, generation, previous, event).await?;
    told(db, moved).await
}

async fn told(db: &mut SqliteConnection, mut moved: Value) -> Result<Value> {
    let work = moved["work_id"].as_str().unwrap_or_default().to_owned();
    let previous = moved["previous_id"].as_str().map(str::to_owned);
    moved["delivery_scope"] = json!(SCOPE);
    moved["accepted_deliveries"] = json!(accepted(db, &work, previous.as_deref()).await?);
    Ok(moved)
}

/// The state of an operation, in upstream's words.
pub(crate) fn status(state: &str) -> &str {
    match state {
        "confirmed" => "succeeded",
        "dispatched" => "executing",
        "intent" => "prepared",
        "unknown" => "uncertain",
        other => other,
    }
}

/// What the Work and its subtasks had begun to send, without naming a place, while `location` was where they sent to:
/// each stays where it began, part by part.
async fn accepted(
    db: &mut SqliteConnection,
    work: &str,
    location: Option<&str>,
) -> Result<Vec<Value>> {
    let sends = sqlx::query(
        "SELECT o.namespace,o.operation_id,o.state,coalesce(json_extract(o.payload,'$.as_file'),0) AS as_file,
          coalesce(json_extract(o.result,'$.error'),'')=?3 AS stopped,there.id AS entry,c.platform
         FROM work_nodes n JOIN work_runs r ON r.work=n.id JOIN operations o ON o.namespace=r.execution
         JOIN work_nodes root ON root.id=n.root
         LEFT JOIN personal_send_moves f ON f.execution=o.namespace AND f.operation=o.operation_id
         LEFT JOIN personal_work_moves m ON m.id=f.location
         JOIN entries there ON there.id=coalesce(m.destination,root.entry)
         JOIN assignments a ON a.id=there.actor_stage JOIN accounts c ON c.id=a.account_id
         WHERE n.root=?1 AND o.action='external' AND o.target='send' AND o.state!='intent' AND f.location IS ?2
          AND json_valid(o.payload) AND json_extract(o.payload,'$.target') IS NULL AND json_extract(o.payload,'$.reply_to') IS NULL
          AND json_extract(o.payload,'$.reply_to_event_id') IS NULL
          AND NOT EXISTS(SELECT 1 FROM social_images i WHERE i.namespace=o.namespace AND i.delivery=o.operation_id)
         ORDER BY o.rowid",
    )
    .bind(work)
    .bind(location)
    .bind(crate::social::send::STOPPED)
    .fetch_all(&mut *db)
    .await?;
    let mut plans = Vec::new();
    for send in sends {
        let (exec, op): (String, String) =
            (send.try_get("namespace")?, send.try_get("operation_id")?);
        // An App is told in one, with no part of its own.
        let parts = sqlx::query(
            "SELECT p.state,d.event,v.kind,CASE WHEN p.target='gateway.dispatch_part'
               THEN coalesce(json_extract(p.payload,'$.part.text'),'')!='' OR json_type(p.payload,'$.part.text_range') IS NOT NULL
               WHEN p.operation_id=?2 THEN coalesce(json_extract(p.payload,'$.text'),'')!=''
               ELSE EXISTS(SELECT 1 FROM json_each(p.payload,'$.message') s WHERE json_extract(s.value,'$.type') IN('text','at')) END AS words
             FROM operations p LEFT JOIN personal_live_deliveries d ON d.namespace=p.namespace AND d.child=p.operation_id
             LEFT JOIN social_part_versions b ON b.namespace=p.namespace AND b.child=p.operation_id
             LEFT JOIN media_versions v ON v.id=b.version
             WHERE p.namespace=?1 AND (p.parent=?2 AND (p.target='gateway.dispatch_part' OR p.target GLOB 'send_*_msg' OR p.target GLOB 'upload_*_file')
               OR p.operation_id=?2 AND ?3 IN('app','acp')) ORDER BY p.ordinal",
        )
        .bind(&exec)
        .bind(&op)
        .bind(send.try_get::<&str, _>("platform")?)
        .fetch_all(&mut *db)
        .await?;
        if parts.is_empty() {
            continue;
        }
        let mut views = Vec::with_capacity(parts.len());
        for part in &parts {
            let mut view = json!({"status":status(part.try_get("state")?)});
            if let Some(event) = part.try_get::<Option<i64>, _>("event")? {
                view["event_id"] = json!(event);
            }
            if part.try_get("words")? {
                view["text_planned"] = json!(true);
            }
            if let Some(kind) = part.try_get::<Option<&str>, _>("kind")? {
                view["attachment_kind"] = json!(if send.try_get("as_file")? {
                    "file"
                } else {
                    kind
                });
            }
            views.push(view);
        }
        let mut plan = json!({"platform":send.try_get::<&str, _>("platform")?,
            "conversation_id":send.try_get::<&str, _>("entry")?,"parts":views});
        if send.try_get("stopped")? {
            plan["stopped"] = json!(true);
        }
        plans.push(plan);
    }
    Ok(plans)
}
