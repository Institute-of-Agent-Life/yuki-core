//! CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS: a turn of her own at a set pace, in the private route
//! an administrator allowed. A slot is admitted once, before and after a restart.
use super::{Action, Config, domain};
use crate::{Result, identity::new_id, social::send::Route};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection, SqlitePool};

const NOTE: &str = "定时自主唤醒：这是按设定节奏的唤醒，不属于任何群，也没有新的真人请求。现在在主人的私聊里，省略 target 的 send 发给主人。你在意的事记在 /workspace/notes/concerns.md，自己用终端维护，可以先看看。\n自主工作唤醒：先按需核对已有 Work、待办及相关资料，静默推进未完成事项、重要的人已表达的关切或事件进展，也可整理工作区、研究或创作。这是你自己的工作唤醒，没有新的真人请求；不要把旧消息当成刚发生。沿原工作保存必要发现和下一步，可委派独立子任务；持续目标本轮暂无变化时，用 wait 等后续信号或复查时间。没有需要继续的工作才安静结束。不要因醒来或群里安静主动开话题、打招呼、追问或找人聊天。已有任务需要反馈、约定提醒到期或重要变化确实需要对方知道或决定时，再用 send 简短说明。";

pub(super) async fn discover(pool: &SqlitePool, slot: &str) -> Result<Vec<String>> {
    Ok(sqlx::query_scalar(
        "SELECT r.person FROM proactive_routes r JOIN proactive_destinations d ON d.person=r.person AND d.entry=r.entry
         WHERE r.enabled AND d.admin AND NOT EXISTS(SELECT 1 FROM self_wakeups s WHERE s.person=r.person AND s.slot=?)
         ORDER BY r.person",
    )
    .bind(slot)
    .fetch_all(pool)
    .await?)
}

pub(super) async fn admit(
    db: &mut SqliteConnection,
    cfg: &Config,
    person: &str,
    slot: &str,
) -> Result<Value> {
    // A wake still under way is this slot's wake as well.
    let route = sqlx::query(
        "SELECT r.entry,r.revision FROM proactive_routes r JOIN proactive_destinations d ON d.person=r.person AND d.entry=r.entry
         WHERE r.person=?1 AND r.enabled AND d.admin AND NOT EXISTS(SELECT 1 FROM self_wakeups s WHERE s.person=r.person AND s.slot=?2)
           AND NOT EXISTS(SELECT 1 FROM self_wakeups s JOIN executions x ON x.origin=s.origin
             WHERE s.person=r.person AND x.state IN('pending','running') AND NOT x.cancelled
               AND NOT EXISTS(SELECT 1 FROM work_held h WHERE h.work=x.work_id))",
    )
    .bind(person)
    .bind(slot)
    .fetch_optional(&mut *db)
    .await?;
    let Some(route) = route else {
        return Ok(Value::Null);
    };
    let origin = format!("wakeup:{}", new_id(db).await?);
    sqlx::query("INSERT INTO main_origins(ref,kind,conversation) VALUES(?,'self',?)")
        .bind(&origin)
        .bind(route.try_get::<&str, _>("entry")?)
        .execute(&mut *db)
        .await?;
    sqlx::query("INSERT INTO self_wakeups(origin,person,slot,route_revision) VALUES(?,?,?,?)")
        .bind(&origin)
        .bind(person)
        .bind(slot)
        .bind(route.try_get::<&str, _>("revision")?)
        .execute(&mut *db)
        .await?;
    let trigger = Action::Trigger {
        id: origin,
        key: slot.into(),
        body: json!({"text":NOTE}).to_string(),
    };
    let made = domain::operator(db, cfg, &trigger).await?;
    let exec = made["execution"].as_str().ok_or("wake turn missing")?;
    crate::work::open(db, cfg, exec, NOTE).await?;
    Ok(made)
}

/// The private route of a wake, or of Work it started, and whether its window is still the current
/// one. A schedule a wake made comes due by itself. None is a run no wake began; an error is a wake whose person or route changed since.
async fn bound(db: &mut SqliteConnection, exec: &str) -> Result<Option<(Route, bool)>> {
    let origin: Option<String> = sqlx::query_scalar(
        "WITH RECURSIVE family(id) AS(SELECT ? UNION SELECT o.parent FROM family f JOIN executions x ON x.id=f.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL AND o.kind!='schedule')
         SELECT s.origin FROM family f JOIN executions x ON x.id=f.id JOIN self_wakeups s ON s.origin=x.origin LIMIT 1",
    )
    .bind(exec)
    .fetch_optional(&mut *db)
    .await?;
    let Some(origin) = origin else {
        return Ok(None);
    };
    let row = sqlx::query(
        "SELECT d.entry,d.stage,d.actor_stage,d.target,t.window,t.window=w.generation AS current FROM self_wakeups s
         JOIN proactive_routes r ON r.person=s.person AND r.revision=s.route_revision AND r.enabled
         JOIN proactive_destinations d ON d.person=r.person AND d.entry=r.entry AND d.admin
         JOIN executions x ON x.origin=s.origin
         JOIN main_turns t ON t.execution=x.id AND t.conversation=d.entry
         JOIN main_windows w ON w.conversation=d.entry
         WHERE s.origin=?",
    )
    .bind(origin)
    .fetch_optional(db)
    .await?
    .ok_or("original wake route changed")?;
    let route = Route {
        entry: row.try_get("entry")?,
        stage: row.try_get("stage")?,
        target: row.try_get::<&str, _>("target")?.parse()?,
        private_stage: Some(row.try_get("actor_stage")?),
        group: false,
        window: row.try_get("window")?,
        revision: None,
    };
    Ok(Some((route, row.try_get("current")?)))
}
pub(crate) async fn authorize(db: &mut SqliteConnection, exec: &str) -> Result<()> {
    bound(db, exec).await.map(|_| ())
}
pub(crate) async fn route(db: &mut SqliteConnection, exec: &str) -> Result<Option<Route>> {
    match bound(db, exec).await? {
        Some((_, false)) => Err("original conversation generation changed".into()),
        found => Ok(found.map(|(route, _)| route)),
    }
}
