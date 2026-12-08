use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// Bound by the authenticated gateway. Caller never supplies an actor or target in the command body.
pub struct Source {
    pub namespace: String,
    pub group: String,
    pub bot: String,
    pub stage: String,
    pub sender: String,
    pub native: String,
    pub occurred: i64,
    pub session: i64,
}
/// A group's one switch and the Bot its route is pinned to. A configured group the switch found
/// unpinned stays unpinned: it keeps its configured route whether the switch is on or off.
pub type Route = (Option<String>, i64, bool);
/// A group switched off by its route's own Bot; `before` is the route that Bot read.
pub struct Disable {
    pub source: Source,
    pub before: Option<Route>,
}
pub struct Recovery {
    pub source: Source,
    pub actor_stage: String,
    pub person: String,
    pub online_stages: Vec<String>,
    pub eligible_stages: Vec<String>,
    pub before: Option<Route>,
}

/// Nothing from a group switched off is accepted, dispatched or delivered.
#[derive(Debug)]
pub struct Closed;
impl std::fmt::Display for Closed {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("original group closed")
    }
}
impl std::error::Error for Closed {}

pub async fn route(
    conn: &mut SqliteConnection,
    namespace: &str,
    group: &str,
) -> Result<Option<Route>> {
    Ok(sqlx::query_as(
        "SELECT stage,revision,enabled FROM recovered_groups WHERE namespace=? AND native_group=?",
    )
    .bind(namespace)
    .bind(group)
    .fetch_optional(conn)
    .await?)
}

/// Whether a conversation's space is a QQ group whose one switch is off.
pub async fn closed(conn: &mut SqliteConnection, space: Option<&str>) -> Result<bool> {
    let Some(Ok(Value::Array(address))) = space.map(serde_json::from_str::<Value>) else {
        return Ok(false);
    };
    let [
        Value::String(platform),
        Value::String(namespace),
        Value::String(group),
    ] = address.as_slice()
    else {
        return Ok(false);
    };
    if platform != "qq" {
        return Ok(false);
    }
    Ok(route(conn, namespace, group)
        .await?
        .is_some_and(|(_, _, enabled)| !enabled))
}

/// The pin a switch leaves: none for a configured group this stage receives by configuration and
/// nothing pinned before, else the stage that answered.
async fn pin(
    conn: &mut SqliteConnection,
    s: &Source,
    before: &Option<Route>,
) -> Result<Option<String>> {
    let configured: Option<String> = sqlx::query_scalar(
        "SELECT stage FROM participation_qq_groups WHERE namespace=? AND native_group=?",
    )
    .bind(&s.namespace)
    .bind(&s.group)
    .fetch_optional(&mut *conn)
    .await?;
    let unpinned = before.as_ref().is_none_or(|(pin, _, _)| pin.is_none())
        && configured.as_deref() == Some(s.stage.as_str());
    Ok((!unpinned).then(|| s.stage.clone()))
}

pub async fn principal(
    conn: &mut SqliteConnection,
    s: &Source,
) -> Result<Option<(String, String)>> {
    Ok(sqlx::query_as("SELECT actor.id,p.id FROM assignments actor JOIN accounts h ON actor.account_id=h.id
      JOIN persons p ON p.id=actor.original_person JOIN persons root ON root.id=coalesce(p.current_root,p.id)
      JOIN assignments bot ON bot.id=? JOIN accounts self ON self.id=bot.account_id WHERE h.native=? AND h.namespace=? AND h.platform='qq'
      AND self.native=? AND self.platform=h.platform AND self.namespace=h.namespace AND bot.kind='self' AND bot.status='active'
      AND actor.kind='person' AND actor.status='active' AND p.enabled AND root.enabled AND root.admin
      AND coalesce(actor.started_at,actor.first_observed)<=? AND coalesce(bot.started_at,bot.first_observed)<=?
      AND (SELECT status FROM assignment_states WHERE stage=actor.id AND at<=? ORDER BY at DESC LIMIT 1)='active'
      AND (SELECT status FROM assignment_states WHERE stage=bot.id AND at<=? ORDER BY at DESC LIMIT 1)='active'")
        .bind(&s.stage).bind(&s.sender).bind(&s.namespace).bind(&s.bot).bind(s.occurred).bind(s.occurred).bind(s.occurred).bind(s.occurred).fetch_optional(conn).await?)
}

/// What an earlier receipt of the same native control says about this one.
#[derive(PartialEq)]
pub enum Replay {
    Fresh,
    /// The same action: answer as before.
    Same,
    /// Another action under the same native message.
    Conflict,
}

/// `enable` is the switch this control asks for; a receipt's action is the switch its after
/// state holds, since an enable always leaves the group on and a disable off.
pub async fn replay(
    conn: &mut SqliteConnection,
    s: &Source,
    actor: &str,
    person: &str,
    enable: bool,
) -> Result<Replay> {
    let prior=sqlx::query("SELECT actor_stage,person,json_extract(after_state,'$[2]') AS enabled FROM group_recovery_receipts WHERE namespace=? AND native_group=? AND stage=? AND native_message=?")
        .bind(&s.namespace).bind(&s.group).bind(&s.stage).bind(&s.native).fetch_optional(conn).await?;
    let Some(row) = prior else {
        return Ok(Replay::Fresh);
    };
    if row.try_get::<String, _>("actor_stage")? != actor
        || row.try_get::<String, _>("person")? != person
    {
        return Err("source control identity conflict".into());
    }
    Ok(if row.try_get::<bool, _>("enabled")? == enable {
        Replay::Same
    } else {
        Replay::Conflict
    })
}

pub async fn apply(conn: &mut SqliteConnection, r: &Recovery) -> Result<Value> {
    let s = &r.source;
    if principal(conn, s).await?.as_ref() != Some(&(r.actor_stage.clone(), r.person.clone())) {
        return Ok(json!("denied"));
    }
    match replay(conn, s, &r.actor_stage, &r.person, true).await? {
        Replay::Same => return Ok(json!("enabled")),
        Replay::Conflict => return Ok(json!("conflict")),
        Replay::Fresh => {}
    }
    for stage in &r.online_stages {
        let enabled:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM assignments WHERE id=? AND kind='self' AND status='active')")
            .bind(stage).fetch_one(&mut *conn).await?;
        if enabled != r.eligible_stages.contains(stage) {
            return Ok(json!("conflict"));
        }
    }
    if route(conn, &s.namespace, &s.group).await? != r.before {
        return Ok(json!("conflict"));
    }
    let pin = pin(conn, s, &r.before).await?;
    sqlx::query("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES(?,?,?,1,1)
      ON CONFLICT(namespace,native_group) DO UPDATE SET stage=excluded.stage,enabled=1,revision=recovered_groups.revision+1
      WHERE recovered_groups.stage IS NOT excluded.stage OR NOT recovered_groups.enabled")
      .bind(&s.namespace).bind(&s.group).bind(&pin).execute(&mut *conn).await?;
    let after = route(conn, &s.namespace, &s.group).await?;
    sqlx::query("INSERT INTO group_recovery_receipts(namespace,native_group,native_message,stage,actor_stage,person,connection,before_state,after_state)
      VALUES(?,?,?,?,?,?,?,?,?)").bind(&s.namespace).bind(&s.group).bind(&s.native).bind(&s.stage).bind(&r.actor_stage)
      .bind(&r.person).bind(s.session).bind(serde_json::to_string(&r.before)?).bind(serde_json::to_string(&after)?).execute(conn).await?;
    Ok(json!("enabled"))
}

/// The one switch off, under the same superuser principal as recovery. The group keeps its
/// route, pinned or not; a replay of the same native command changes nothing.
pub async fn disable(conn: &mut SqliteConnection, r: &Disable) -> Result<Value> {
    let s = &r.source;
    let Some((actor_stage, person)) = principal(conn, s).await? else {
        return Ok(json!("denied"));
    };
    match replay(conn, s, &actor_stage, &person, false).await? {
        Replay::Same => return Ok(json!("disabled")),
        Replay::Conflict => return Ok(json!("conflict")),
        Replay::Fresh => {}
    }
    if route(conn, &s.namespace, &s.group).await? != r.before {
        return Ok(json!("conflict"));
    }
    let pin = pin(conn, s, &r.before).await?;
    sqlx::query("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES(?,?,?,0,1)
      ON CONFLICT(namespace,native_group) DO UPDATE SET enabled=0,revision=recovered_groups.revision+1 WHERE recovered_groups.enabled")
      .bind(&s.namespace).bind(&s.group).bind(&pin).execute(&mut *conn).await?;
    let after = route(conn, &s.namespace, &s.group).await?;
    sqlx::query("INSERT INTO group_recovery_receipts(namespace,native_group,native_message,stage,actor_stage,person,connection,before_state,after_state)
      VALUES(?,?,?,?,?,?,?,?,?)").bind(&s.namespace).bind(&s.group).bind(&s.native).bind(&s.stage).bind(&actor_stage)
      .bind(&person).bind(s.session).bind(serde_json::to_string(&r.before)?).bind(serde_json::to_string(&after)?).execute(conn).await?;
    Ok(json!("disabled"))
}
