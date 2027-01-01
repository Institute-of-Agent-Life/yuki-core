use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// Bound by the authenticated gateway. Caller never supplies an actor or target in the command body.
#[derive(Clone)]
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

/// A QQ group number in its one spelling: decimal, no sign, no leading zero. OneBot sends it as a
/// JSON number; operators and older rows wrote it as text, sometimes with leading zeros.
pub fn number(value: &Value) -> Option<String> {
    let id = match value {
        Value::Number(id) => id.as_u64()?,
        Value::String(id)
            if (1..=20).contains(&id.len()) && id.bytes().all(|b| b.is_ascii_digit()) =>
        {
            id.parse().ok()?
        }
        _ => return None,
    };
    (id > 0 && i64::try_from(id).is_ok()).then(|| id.to_string())
}

/// One QQ group, however the space naming it was spelled.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Group {
    pub namespace: String,
    pub native: String,
}

impl Group {
    /// The group a space names for a Bot receiving on `platform` and `namespace`. An address
    /// `["qq", namespace, id]` names its own group, its ID a string or an integer; OneBot's legacy
    /// bare ID, a JSON string or number or plain text, names the receiving Bot's group of that ID.
    /// A space with no digit is a label, no QQ group, as before; one with digits that is not a
    /// group number is refused.
    pub fn parse(space: &str, platform: &str, namespace: &str) -> Result<Option<Self>> {
        let id = |value: &Value| number(value).ok_or("invalid QQ group number");
        let (namespace, native) = match serde_json::from_str::<Value>(space) {
            Ok(Value::Array(address)) => match address.as_slice() {
                [Value::String(qq), Value::String(namespace), native] if qq == "qq" => {
                    (namespace.clone(), id(native)?)
                }
                [Value::String(qq), ..] if qq == "qq" => {
                    return Err("invalid QQ group address".into());
                }
                _ => return Ok(None),
            },
            _ if platform != "qq" => return Ok(None),
            Ok(native @ Value::Number(_)) => (namespace.to_owned(), id(&native)?),
            Ok(Value::String(text)) => return Self::text(&text, namespace),
            Ok(_) => return Ok(None),
            Err(_) => return Self::text(space, namespace),
        };
        Ok(Some(Self { namespace, native }))
    }

    fn text(text: &str, namespace: &str) -> Result<Option<Self>> {
        if !text.bytes().any(|b| b.is_ascii_digit()) {
            return Ok(None);
        }
        let native = number(&Value::String(text.to_owned())).ok_or("invalid QQ group number")?;
        Ok(Some(Self {
            namespace: namespace.to_owned(),
            native,
        }))
    }

    /// The one spelling a group is stored and keyed by.
    pub fn space(&self) -> String {
        json!(["qq", self.namespace, self.native]).to_string()
    }

    /// The group ID OneBot sends to.
    pub fn id(&self) -> Result<i64> {
        Ok(self.native.parse()?)
    }
}

/// The platform and namespace a Bot stage receives on.
pub async fn receiver(
    conn: &mut SqliteConnection,
    stage: &str,
) -> Result<Option<(String, String)>> {
    Ok(sqlx::query_as(
        "SELECT a.platform,a.namespace FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE s.id=?",
    )
    .bind(stage)
    .fetch_optional(&mut *conn)
    .await?)
}

/// The QQ group a space names, read the way the Bot `stage` receives it.
pub async fn group(conn: &mut SqliteConnection, space: &str, stage: &str) -> Result<Option<Group>> {
    match receiver(conn, stage).await? {
        Some((platform, namespace)) => Group::parse(space, &platform, &namespace),
        None => Ok(None),
    }
}

/// The space admission stores and keys a frame by: a QQ group in its one spelling, any other space
/// as it came. A space that names no valid QQ group number is refused here.
pub async fn canonical(
    conn: &mut SqliteConnection,
    space: Option<&str>,
    stage: &str,
) -> Result<Option<String>> {
    let Some(space) = space else {
        return Ok(None);
    };
    Ok(Some(match group(conn, space, stage).await? {
        Some(group) => group.space(),
        None => space.to_owned(),
    }))
}

/// Other spellings of `group` that rows stored before admission kept one spelling per group still
/// carry. Every decimal spelling of a number contains its one spelling, which bounds the scan.
pub async fn spellings(conn: &mut SqliteConnection, group: &Group) -> Result<Vec<String>> {
    let found: Vec<String> = sqlx::query_scalar(
        "SELECT DISTINCT space FROM entries WHERE scope='group' AND space<>? AND instr(space,?)>0",
    )
    .bind(group.space())
    .bind(&group.native)
    .fetch_all(&mut *conn)
    .await?;
    Ok(found
        .into_iter()
        .filter(|space| {
            Group::parse(space, "qq", &group.namespace)
                .ok()
                .flatten()
                .as_ref()
                == Some(group)
        })
        .collect())
}

/// Whether a stored spelling is this group for certain: it says its account space itself, or every message
/// received under it came through that space.
pub(super) async fn received_only_by(
    conn: &mut SqliteConnection,
    space: &str,
    group: &Group,
) -> Result<bool> {
    // Read for a Bot of no account space, only an address still names the group's own.
    if Group::parse(space, "qq", "").ok().flatten().as_ref() == Some(group) {
        return Ok(true);
    }
    Ok(sqlx::query_scalar(
        "SELECT count(*)>0 AND coalesce(min(a.platform='qq' AND a.namespace=?),0) FROM entries d
         JOIN events e ON e.entry_id=d.id JOIN accounts a ON a.id=e.account_id WHERE d.scope='group' AND d.space=?",
    )
    .bind(&group.namespace)
    .bind(space)
    .fetch_one(conn)
    .await?)
}

fn native_key(space: &str) -> String {
    use sha2::{Digest, Sha256};
    format!("gateway-group:{:x}", Sha256::digest(space.as_bytes()))
}

/// One switch per canonical platform/namespace/space, shared across topics. The
/// receipt, authority check and switch mutation share the Host writer transaction.
pub(crate) async fn admit_native(
    conn: &mut SqliteConnection,
    plugin: &str,
    platform: &str,
    mut frame: super::admit::Frame,
    accept: bool,
) -> Result<(Value, bool)> {
    use super::admit::{self, Kind, Segment};
    use crate::operator::domain;
    use sha2::{Digest, Sha256};

    let Some(space) = frame
        .space
        .clone()
        .filter(|_| matches!(platform, "telegram" | "feishu" | "lark"))
    else {
        return admit::from_gateway(conn, frame, accept).await;
    };
    // The fingerprint below is kept as well, so a typed credential leaves the message before it is made.
    crate::commands::secrets::mask(&mut frame);
    let key = native_key(&space);
    let previous = domain::get(conn, &key).await?.unwrap_or_default();
    let disabled = previous["enabled"] == false;
    let control = super::reading::switched(conn, &frame).await?;
    let original: Option<bool> = sqlx::query_scalar(
        "SELECT coalesce(json_extract(e.envelope,'$.segments[0].kind') LIKE 'group-suppressed:%',0)
         FROM host_ingress h JOIN events e ON e.id=h.event WHERE h.plugin=? AND h.source=?",
    )
    .bind(plugin)
    .bind(&frame.source)
    .fetch_optional(&mut *conn)
    .await?;
    let occurred = frame.occurred;
    let account = frame.account.clone();
    let observed = frame.observed;
    // Retain a replay fingerprint, never a recoverable message or media segment.
    if original.unwrap_or(disabled || control.is_some()) {
        let fingerprint = Sha256::digest(serde_json::to_vec(&(
            &frame.kind,
            &frame.segments,
            &frame.sender,
        ))?);
        frame.kind = Kind::Data;
        frame.sender = None;
        frame.segments = vec![Segment::Opaque {
            kind: format!("group-suppressed:{fingerprint:x}"),
            card: None,
        }];
    }
    let receipt =
        admit::from_gateway(conn, frame, accept && !disabled && control.is_none()).await?;
    // Counted before it is known whether the sender may switch the group, as upstream counts it.
    let allowed = match (control, receipt.0["event"].as_i64()) {
        (Some(_), Some(event)) if accept && receipt.1 => {
            super::limits::admit_switch(conn, event, disabled).await?
        }
        _ => true,
    };
    if let (Some(enabled), Some(at)) = (control, occurred)
        && accept
        && allowed
        && receipt.1
        && previous["occurred"].as_i64().is_none_or(|last| at >= last)
    {
        let actor =
            crate::identity::assignment::resolve(conn, &account, observed, occurred).await?;
        if actor["status"] == "active" && actor["status_at_source"] == "active"
            && sqlx::query_scalar::<_, bool>(
                "SELECT EXISTS(SELECT 1 FROM persons WHERE id=? AND current_root IS NULL AND admin AND enabled)",
            )
            .bind(actor["original"].as_str())
            .fetch_one(&mut *conn)
            .await?
        {
            domain::put(conn, &key, &json!({"enabled":enabled,"event":receipt.0["event"],"occurred":at})).await?;
            if !enabled {
                sqlx::query(
                    "UPDATE host_command_events SET state='refused' WHERE state='queued' AND event IN
                    (SELECT e.id FROM events e JOIN entries d ON d.id=e.entry_id WHERE d.scope='group' AND d.space=?)",
                )
                .bind(space)
                .execute(conn)
                .await?;
            }
        }
    }
    Ok(receipt)
}

/// The one check every path makes, each in its own final transaction: whether the group a space
/// names, read the way the Bot `stage` receives it, has its one switch off.
pub async fn closed(conn: &mut SqliteConnection, space: Option<&str>, stage: &str) -> Result<bool> {
    let Some(space) = space else {
        return Ok(false);
    };
    let Some((platform, namespace)) = receiver(conn, stage).await? else {
        return Ok(false);
    };
    if matches!(platform.as_str(), "telegram" | "feishu" | "lark") {
        return Ok(crate::operator::domain::get(conn, &native_key(space))
            .await?
            .is_some_and(|switch| switch["enabled"] == false));
    }
    // A space that names no valid group number names no group to be closed; admission refuses it.
    let Ok(Some(group)) = Group::parse(space, &platform, &namespace) else {
        return Ok(false);
    };
    Ok(route(conn, &group.namespace, &group.native)
        .await?
        .is_some_and(|(_, _, enabled)| !enabled))
}

/// Whether the group an execution's source came from is closed now.
pub async fn source_closed(conn: &mut SqliteConnection, execution: &str) -> Result<bool> {
    let source: Option<(Option<String>, String)> = sqlx::query_as(
        "SELECT d.space,e.bot_stage FROM executions x JOIN events e ON e.id=x.source JOIN entries d ON d.id=e.entry_id WHERE x.id=?",
    )
    .bind(execution)
    .fetch_optional(&mut *conn)
    .await?;
    match source {
        Some((space, stage)) => closed(conn, space.as_deref(), &stage).await,
        None => Ok(false),
    }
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
      AND self.native=? AND self.platform=h.platform AND self.namespace=h.namespace AND bot.kind='self' AND bot.status='active' AND bot.ingest_eligible
      AND actor.kind='person' AND actor.status='active' AND p.enabled AND root.enabled AND root.admin
      AND coalesce(actor.started_at,actor.first_observed)<=? AND coalesce(bot.started_at,bot.first_observed)<=?
      AND (SELECT status FROM assignment_states WHERE stage=actor.id AND at<=? ORDER BY at DESC LIMIT 1)='active'
      AND (SELECT status FROM assignment_states WHERE stage=bot.id AND at<=? ORDER BY at DESC LIMIT 1)='active'")
        .bind(&s.stage).bind(&s.sender).bind(&s.namespace).bind(&s.bot).bind(s.occurred).bind(s.occurred).bind(s.occurred).bind(s.occurred).fetch_optional(conn).await?)
}

/// Whether the sender is a superuser now, whatever their Bot may do.
pub(crate) async fn superuser(conn: &mut SqliteConnection, s: &Source) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM accounts h JOIN assignments actor ON actor.account_id=h.id AND actor.kind='person' AND actor.status='active'
          JOIN persons p ON p.id=actor.original_person AND p.enabled JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled AND root.admin
          WHERE h.platform='qq' AND h.namespace=? AND h.native=?)",
    )
    .bind(&s.namespace)
    .bind(&s.sender)
    .fetch_one(conn)
    .await?)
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
/// Whether a Bot is one that receives messages now.
pub(crate) async fn receives(conn: &mut SqliteConnection, stage: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM assignments WHERE id=? AND kind='self' AND status='active' AND ingest_eligible)",
    )
    .bind(stage)
    .fetch_one(conn)
    .await?)
}

/// What the person who switched a group by a command reads: from, to, and the command that undoes it.
pub(crate) fn switched(space: &str, before: bool, after: bool) -> String {
    let state = |on| if on { "启用" } else { "停用" };
    let back = if after { "disable" } else { "enable" };
    format!(
        "已{1}群 {space}：{0} → {1}，已立即生效。撤回：/ai admin group {space} {back}",
        state(before),
        state(after)
    )
}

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
        // The Bot this was proved for may no longer receive; otherwise its sender may no longer ask.
        return Ok(json!(if receives(conn, &s.stage).await? {
            "denied"
        } else {
            "conflict"
        }));
    }
    match replay(conn, s, &r.actor_stage, &r.person, true).await? {
        Replay::Same => return Ok(json!("handled")),
        Replay::Conflict => return Ok(json!("conflict")),
        Replay::Fresh => {}
    }
    if route(conn, &s.namespace, &s.group).await? != r.before {
        return Ok(json!("conflict"));
    }
    let pin = pin(conn, s, &r.before).await?;
    sqlx::query("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES(?,?,?,1,1)
      ON CONFLICT(namespace,native_group) DO UPDATE SET stage=excluded.stage,enabled=1,paused=0,switched=1,revision=recovered_groups.revision+1
      WHERE recovered_groups.stage IS NOT excluded.stage OR NOT recovered_groups.enabled OR recovered_groups.paused")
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
        Replay::Conflict => return Ok(json!("used")),
        Replay::Fresh => {}
    }
    if route(conn, &s.namespace, &s.group).await? != r.before {
        return Ok(json!("conflict"));
    }
    let pin = pin(conn, s, &r.before).await?;
    sqlx::query("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES(?,?,?,0,1)
      ON CONFLICT(namespace,native_group) DO UPDATE SET enabled=0,paused=0,switched=1,revision=recovered_groups.revision+1 WHERE recovered_groups.enabled")
      .bind(&s.namespace).bind(&s.group).bind(&pin).execute(&mut *conn).await?;
    let after = route(conn, &s.namespace, &s.group).await?;
    sqlx::query("INSERT INTO group_recovery_receipts(namespace,native_group,native_message,stage,actor_stage,person,connection,before_state,after_state)
      VALUES(?,?,?,?,?,?,?,?,?)").bind(&s.namespace).bind(&s.group).bind(&s.native).bind(&s.stage).bind(&actor_stage)
      .bind(&person).bind(s.session).bind(serde_json::to_string(&r.before)?).bind(serde_json::to_string(&after)?).execute(&mut *conn).await?;
    refuse_queued(
        conn,
        &Group {
            namespace: s.namespace.clone(),
            native: s.group.clone(),
        },
    )
    .await?;
    Ok(json!("disabled"))
}

/// The one switch, set by an administrator who does not speak through the group's own Bot. The group keeps
/// its route. Returns whether anything changed, and nothing for a group no Bot has a route to.
pub(crate) async fn switch(
    conn: &mut SqliteConnection,
    space: &str,
    stage: &str,
    enable: bool,
) -> Result<Option<bool>> {
    let Some(group) = group(conn, space, stage).await? else {
        return Ok(None);
    };
    let before = route(conn, &group.namespace, &group.native).await?;
    if before.is_none() {
        let configured: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM participation_qq_groups WHERE namespace=? AND native_group=?)",
        )
        .bind(&group.namespace)
        .bind(&group.native)
        .fetch_one(&mut *conn)
        .await?;
        if !configured {
            return Ok(None);
        }
    }
    // A configured group that was never switched is on.
    if before.is_none_or(|(_, _, enabled)| enabled) == enable {
        return Ok(Some(false));
    }
    sqlx::query(
        "INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES(?1,?2,NULL,?3,1)
         ON CONFLICT(namespace,native_group) DO UPDATE SET enabled=?3,paused=0,switched=1,revision=recovered_groups.revision+1",
    )
    .bind(&group.namespace)
    .bind(&group.native)
    .bind(enable)
    .execute(&mut *conn)
    .await?;
    if !enable {
        refuse_queued(conn, &group).await?;
    }
    Ok(Some(true))
}

/// Commands of the group still waiting for their plugin are settled refused with the disable, so
/// an enable right after it does not let them through.
async fn refuse_queued(conn: &mut SqliteConnection, closed: &Group) -> Result<()> {
    let queued: Vec<(i64, String, String)> = sqlx::query_as(
        "SELECT c.event,d.space,e.bot_stage FROM host_command_events c JOIN events e ON e.id=c.event
         JOIN entries d ON d.id=e.entry_id WHERE c.state='queued' AND d.scope='group' AND d.space IS NOT NULL",
    )
    .fetch_all(&mut *conn)
    .await?;
    for (event, space, stage) in queued {
        if group(conn, &space, &stage).await.ok().flatten().as_ref() == Some(closed) {
            sqlx::query(
                "UPDATE host_command_events SET state='refused' WHERE event=? AND state='queued'",
            )
            .bind(event)
            .execute(&mut *conn)
            .await?;
        }
    }
    Ok(())
}
