use super::{
    GroupPolicy, Inner,
    frame::{id, user},
};
use crate::{
    Result,
    ingress::{
        group_recovery::{self as domain, Disable, Recovery, Source},
        limits::{self, LATE, Switch},
        reading, takeover,
    },
    store::Mutation,
};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    sync::{Arc, atomic::Ordering},
    time::Duration,
};
use tokio::sync::oneshot;

/// The short and long forms share the same native group authorization and replay checks.
#[derive(Clone, Copy, PartialEq)]
pub(super) enum Control {
    Enable,
    Disable,
}

/// The words of a group message that holds nothing but text, after a mention of the Bot in front of them.
fn words(packet: &Value, bot: &str) -> Option<String> {
    // The same words in private are a command like any other, which says where a switch belongs.
    if packet["post_type"] != "message" || packet["message_type"] != "group" {
        return None;
    }
    match &packet["message"] {
        Value::String(s) => Some(s.clone()),
        Value::Array(parts) => {
            let mut text = String::new();
            let mut addressed = false;
            for part in parts {
                match part["type"].as_str() {
                    Some("text") => text.push_str(part["data"]["text"].as_str().unwrap_or("")),
                    Some("at")
                        if !addressed
                            && text.trim().is_empty()
                            && user(&part["data"]["qq"]).as_deref() == Some(bot) =>
                    {
                        addressed = true
                    }
                    _ => return None,
                }
            }
            Some(text)
        }
        _ => None,
    }
}

pub(super) fn command(packet: &Value, bot: &str) -> Option<Control> {
    Some(match reading::switch(&words(packet, bot)?)? {
        true => Control::Enable,
        false => Control::Disable,
    })
}

/// Whether a group message is any command this Host answers.
pub(super) fn commanded(packet: &Value, bot: &str) -> bool {
    words(packet, bot)
        .as_deref()
        .and_then(crate::commands::command)
        .is_some_and(crate::commands::known)
}

pub(super) type Topology = BTreeMap<String, u64>;
pub(super) fn topology(inner: &Inner) -> Topology {
    inner
        .active
        .lock()
        .unwrap()
        .iter()
        .map(|(bot, p)| (bot.clone(), p.session))
        .collect()
}

pub(super) async fn eligible(inner: &Inner, online: &Topology) -> Result<Topology> {
    let rows: Vec<String> = sqlx::query_scalar(
        "SELECT s.id FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE s.kind='self'
      AND s.status='active' AND s.ingest_eligible AND a.platform='qq' AND a.namespace=?",
    )
    .bind(&inner.namespace)
    .fetch_all(inner.store.readers())
    .await?;
    Ok(online
        .iter()
        .filter(|(b, _)| rows.contains(&inner.stage(b)))
        .map(|(b, s)| (b.clone(), *s))
        .collect())
}

/// Which of these Bots are in the group. `why` marks the questions of one purpose.
pub(super) async fn members(
    inner: &Inner,
    peers: &Topology,
    group: &str,
    why: &str,
) -> Result<Vec<String>> {
    let group_num: i64 = group.parse()?;
    let mut pending = Vec::new();
    for (bot, session) in peers {
        let echo = format!(
            "{why}-{session}-{}",
            inner.next.fetch_add(1, Ordering::Relaxed)
        );
        let action = json!({"action":"get_group_member_info","params":{"user_id":bot.parse::<i64>()?,"group_id":group_num,"no_cache":true},"echo":echo});
        let (sender, reply) = oneshot::channel();
        let mut active = inner.active.lock().unwrap();
        let peer = active
            .get_mut(bot)
            .filter(|p| p.session == *session)
            .ok_or("connection changed")?;
        // Bound lost responses independently of socket lifetime.
        peer.probes.retain(|_, tx| !tx.is_closed());
        if peer.probes.len() >= 32 {
            return Err("probe limit".into());
        }
        peer.tx.try_send(action.to_string())?;
        peer.probes.insert(echo, sender);
        pending.push((bot, reply));
    }
    let mut found = Vec::new();
    tokio::time::timeout(Duration::from_secs(3), async {
        for (bot, reply) in pending {
            let v: Value = reply.await?;
            // The platform answered that it has no such member. No answer at all is unknown, not a no.
            if v["status"] == "failed" && v["retcode"].as_i64().is_some_and(|code| code != 0) {
                continue;
            }
            if v["status"] != "ok" || v["retcode"] != 0 {
                return Err("membership unavailable".into());
            }
            // Upstream reads the account in the answer and nothing else of it.
            if user(&v["data"]["user_id"]).as_ref() == Some(bot) {
                found.push(bot.clone());
            }
        }
        Ok::<(), Box<dyn std::error::Error + Send + Sync>>(())
    })
    .await??;
    Ok(found)
}

async fn recover(inner: &Inner, s: Source) -> Result<&'static str> {
    let mut tx = inner.store.readers().begin().await?;
    let Some((actor_stage, person)) = domain::principal(&mut tx, &s).await? else {
        // Upstream tells the superuser, and nobody else, that this Bot is one that hears no group.
        let unheard =
            domain::superuser(&mut tx, &s).await? && !domain::receives(&mut tx, &s.stage).await?;
        return Ok(if unheard { "unavailable" } else { "denied" });
    };
    match domain::replay(&mut tx, &s, &actor_stage, &person, true).await? {
        domain::Replay::Same => return Ok("handled"),
        domain::Replay::Conflict => return Ok("conflict"),
        domain::Replay::Fresh => {}
    }
    let before = domain::route(&mut tx, &s.namespace, &s.group).await?;
    drop(tx);
    let online = topology(inner);
    if online.get(&s.bot).copied() != Some(s.session as u64) {
        return Ok("conflict");
    }
    let mut remaining = eligible(inner, &online).await?;
    // An unpinned configured group is first the designated ingress's.
    let pin = before
        .as_ref()
        .and_then(|(stage, _, _)| stage.as_ref())
        .and_then(|stage| inner.bot_of(stage))
        .or_else(|| {
            inner
                .groups
                .contains_key(&s.group)
                .then_some(inner.designated.as_str())
        });
    let mut found = Vec::new();
    if let Some(pin) = pin
        && let Some(generation) = remaining.remove(pin)
    {
        let primary = Topology::from([(pin.to_owned(), generation)]);
        found = members(inner, &primary, &s.group, "member").await?;
    }
    if found.is_empty() {
        found = members(inner, &remaining, &s.group, "member").await?;
    }
    let chosen = match found.as_slice() {
        [one] => one,
        [] => return Ok("unavailable"),
        _ => return Ok("ambiguous"),
    };
    if chosen != &s.bot {
        return Ok("not_ingest");
    }
    // Serialize only the final connection check and local writer commit with socket replacement. The proof
    // is of the chosen Bot's connection: another Bot coming or going meanwhile changes nothing of it.
    let _pin = inner.topology.read().await;
    if topology(inner).get(chosen) != online.get(chosen) {
        return Ok("conflict");
    }
    let result = inner
        .store
        .write(Mutation::RecoverGroup(Box::new(Recovery {
            source: s,
            actor_stage,
            person,
            before,
        })))
        .await?;
    Ok(match result.as_str() {
        Some("enabled") => "enabled",
        Some("handled") => "handled",
        Some("denied") => "denied",
        _ => "conflict",
    })
}

/// The Bot that answers for a group: the one its route is pinned to, else the designated ingress of a
/// configured group.
pub(super) fn owner<'a>(
    inner: &'a Inner,
    group: &str,
    route: &Option<domain::Route>,
) -> Option<&'a str> {
    match route.as_ref().and_then(|(stage, _, _)| stage.as_ref()) {
        Some(stage) => inner.bot_of(stage),
        None => inner
            .groups
            .contains_key(group)
            .then_some(inner.designated.as_str()),
    }
}

/// Switch a group off. Only the Bot that owns its route answers: the pinned Bot, else the
/// designated ingress of a configured group.
async fn disable(inner: &Inner, s: Source) -> Result<&'static str> {
    let before = {
        let mut reader = inner.store.readers().acquire().await?;
        domain::route(&mut reader, &s.namespace, &s.group).await?
    };
    if owner(inner, &s.group, &before) != Some(s.bot.as_str()) {
        return Ok("not_ingest");
    }
    // Nothing is heard in a group that is off already.
    if before.as_ref().is_some_and(|(_, _, enabled)| !enabled) {
        return Ok("closed");
    }
    let result = inner
        .store
        .write(Mutation::DisableGroup(Box::new(Disable {
            source: s,
            before,
        })))
        .await?;
    Ok(match result.as_str() {
        Some("disabled") => "disabled",
        Some("denied") => "denied",
        Some("used") => "used",
        _ => "conflict",
    })
}

/// None when the switch may go on; else what its sender is told, empty when they were told before.
async fn allowed(inner: &Inner, s: &Source, control: Control) -> Result<Option<&'static str>> {
    if !limits::counts() {
        return Ok(None);
    }
    let asked = Switch {
        source: s.clone(),
        enable: control == Control::Enable,
    };
    let answer = inner
        .store
        .write(Mutation::LimitSwitch(Box::new(asked)))
        .await?;
    Ok(if answer["allowed"] == true {
        None
    } else if answer["first"] == true {
        Some(LATE)
    } else {
        Some("")
    })
}

/// Where a group message came from, as a control names it. Personal or synthetic envelopes and other Bots
/// never acquire a native group control target.
fn source(inner: &Inner, bot: &str, session: u64, packet: &Value) -> Option<Source> {
    if packet["message_type"] != "group" {
        return None;
    }
    let sender = user(&packet["user_id"])?;
    if inner.bots.contains_key(&sender) || packet["sender"]["is_bot"] == true {
        return None;
    }
    Some(Source {
        namespace: inner.namespace.clone(),
        group: domain::number(&packet["group_id"])?,
        bot: bot.to_owned(),
        stage: inner.stage(bot),
        sender,
        native: id(&packet["message_id"])?,
        occurred: packet["time"].as_i64()?.checked_mul(1000)?,
        session: i64::try_from(session).ok()?,
    })
}

/// Say something in a group through the connection a message came on, while it is the Bot's.
fn say(inner: &Inner, bot: &str, session: u64, group: i64, text: &str) {
    if let Some(peer) = inner
        .active
        .lock()
        .unwrap()
        .get(bot)
        .filter(|p| p.session == session)
    {
        let payload = json!({"action":"send_group_msg","params":{"group_id":group,"message":text},
            "echo":format!("control-{session}-{}",inner.next.fetch_add(1,Ordering::Relaxed))});
        let _ = peer.tx.try_send(payload.to_string());
    }
}

/// What the person who switched a group reads, in upstream's words. Nothing, when another Bot answers for the
/// group, and when a group that is not open here is switched by somebody who may not.
fn said(control: Control, result: &str, group: &str) -> Option<String> {
    let text = match (control, result) {
        (_, "not_ingest" | "closed") => return None,
        (Control::Enable, "enabled") => "已启用当前群并恢复可用路由；会话和记忆保持不变。",
        (Control::Enable, "handled") => {
            "该启用请求已处理；如需再次恢复，请发送一条新的 /ai admin group current enable。"
        }
        (Control::Enable, "ambiguous") => {
            "无法恢复：有多个可用账号且没有有效的接入账号，请先停用其他连接后重试。"
        }
        (Control::Enable, "conflict") => {
            "恢复未执行：路由或连接刚发生变化，请重新发送 /ai admin group current enable。"
        }
        (Control::Enable, "denied") => "操作未完成：“group enable”只限超级管理员。",
        (Control::Enable, _) => "无法恢复：当前群未配置、账号不可用或群成员验证失败。",
        (Control::Disable, "disabled") => return Some(domain::switched(group, true, false)),
        (Control::Disable, "used") => {
            "操作未完成：idempotency_conflict。这次请求已经执行过另一个内容，没有再执行。"
        }
        (Control::Disable, "conflict") => {
            "操作未完成：version_conflict。刚被别处改过，没有覆盖。先重新查看，再决定要不要改。"
        }
        (Control::Disable, "denied") => "操作未完成：“group disable”只限超级管理员。",
        (Control::Disable, _) => "操作未完成：没有完成。",
    };
    Some(text.to_owned())
}

/// Whether a group is open to this Bot, so that a command in it is answered at all.
async fn open(inner: &Inner, s: &Source) -> Result<bool> {
    let mut reader = inner.store.readers().acquire().await?;
    let route = domain::route(&mut reader, &s.namespace, &s.group).await?;
    let enabled = match &route {
        Some((_, _, enabled)) => *enabled,
        None => !matches!(inner.groups.get(&s.group), None | Some(GroupPolicy::Paused)),
    };
    Ok(enabled
        && owner(inner, &s.group, &route) == Some(s.bot.as_str())
        && domain::receives(&mut reader, &s.stage).await?)
}

/// A command in a group that is configured as paused, or that several Bots could answer, did not run. Upstream says
/// so to a superuser, with the command that opens the group, and to nobody else; a group switched off hears nothing.
pub(super) async fn hint(inner: Arc<Inner>, bot: String, session: u64, packet: Value) {
    const PAUSED: &str = "当前群接入路由已暂停，命令未执行。请超级管理员在本群发送 /ai admin group current enable 恢复。";
    let Some(source) = source(&inner, &bot, session, &packet) else {
        return;
    };
    let Ok(group) = source.group.parse::<i64>() else {
        return;
    };
    if paused(&inner, &source).await.unwrap_or(false)
        && first(&inner, &source, words(&packet, &bot).unwrap_or_default())
    {
        say(&inner, &bot, session, group, PAUSED);
    }
}

/// Whether no other Bot in the group has answered this command. Each has it under a number of its own.
fn first(inner: &Inner, s: &Source, words: String) -> bool {
    let command = json!([s.group, s.sender, s.occurred, words.trim()]).to_string();
    let now = std::time::Instant::now();
    let mut hinted = inner.hinted.lock().unwrap();
    hinted.retain(|_, at| now.duration_since(*at) < Duration::from_secs(600));
    hinted.insert(command, now).is_none()
}

async fn paused(inner: &Inner, s: &Source) -> Result<bool> {
    let mut reader = inner.store.readers().acquire().await?;
    let route = domain::route(&mut reader, &s.namespace, &s.group).await?;
    Ok(takeover::paused(&mut reader, &s.namespace, &s.group).await?
        && owner(inner, &s.group, &route)
            .is_none_or(|bot| bot == s.bot || !topology(inner).contains_key(bot))
        && domain::principal(&mut reader, s).await?.is_some())
}

pub(super) async fn handle(
    inner: Arc<Inner>,
    bot: String,
    session: u64,
    packet: Value,
    control: Control,
) {
    let Some(source) = source(&inner, &bot, session, &packet) else {
        return;
    };
    let Ok(group) = source.group.parse::<i64>() else {
        return;
    };
    let text = match allowed(&inner, &source, control).await {
        Ok(None) => {
            let result = match control {
                Control::Enable => recover(&inner, source.clone()).await,
                Control::Disable => disable(&inner, source.clone()).await,
            };
            let mut result = result.unwrap_or("unavailable");
            if result == "denied" && !open(&inner, &source).await.unwrap_or(false) {
                result = "closed";
            }
            let space = json!(["qq", source.namespace, source.group]).to_string();
            let Some(text) = said(control, result, &space) else {
                return;
            };
            text
        }
        Ok(Some(refusal)) if !refusal.is_empty() => refusal.to_owned(),
        // Refused and said so before, or not counted: nothing is switched.
        _ => return,
    };
    say(&inner, &bot, session, group, &text);
}
