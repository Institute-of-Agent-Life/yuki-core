use super::{
    Inner,
    frame::{id, user},
};
use crate::{
    Result,
    ingress::{
        group_recovery::{self as domain, Disable, Recovery, Source},
        limits::{self, LATE, Switch},
        reading,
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

pub(super) fn command(packet: &Value, bot: &str) -> Option<Control> {
    // The same words in private are a command like any other, which says where a switch belongs.
    if packet["post_type"] != "message" || packet["message_type"] != "group" {
        return None;
    }
    let text = match &packet["message"] {
        Value::String(s) => s.clone(),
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
            text
        }
        _ => return None,
    };
    Some(match reading::switch(&text)? {
        true => Control::Enable,
        false => Control::Disable,
    })
}

type Topology = BTreeMap<String, u64>;
fn topology(inner: &Inner) -> Topology {
    inner
        .active
        .lock()
        .unwrap()
        .iter()
        .map(|(bot, p)| (bot.clone(), p.session))
        .collect()
}

async fn eligible(inner: &Inner, online: &Topology) -> Result<Topology> {
    let rows: Vec<String> = sqlx::query_scalar(
        "SELECT s.id FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE s.kind='self'
      AND s.status='active' AND a.platform='qq' AND a.namespace=?",
    )
    .bind(&inner.namespace)
    .fetch_all(inner.store.readers())
    .await?;
    Ok(online
        .iter()
        .filter(|(b, _)| rows.contains(&inner.bots[*b].stage))
        .map(|(b, s)| (b.clone(), *s))
        .collect())
}

async fn members(inner: &Inner, peers: &Topology, group: &str) -> Result<Vec<String>> {
    let group_num: i64 = group.parse()?;
    let mut pending = Vec::new();
    for (bot, session) in peers {
        let echo = format!(
            "member-{session}-{}",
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
            if v["status"] != "ok" || v["retcode"] != 0 {
                return Err("membership unavailable".into());
            }
            let member = v["data"].as_object().ok_or("invalid membership result")?;
            if member.is_empty() {
                continue;
            }
            if user(&v["data"]["user_id"]).as_ref() != Some(bot)
                || (member.contains_key("group_id")
                    && domain::number(&v["data"]["group_id"]).as_deref() != Some(group))
            {
                return Err("membership response belongs to a different target".into());
            }
            found.push(bot.clone());
        }
        Ok::<(), Box<dyn std::error::Error + Send + Sync>>(())
    })
    .await??;
    Ok(found)
}

async fn recover(inner: &Inner, s: Source) -> Result<&'static str> {
    let mut tx = inner.store.readers().begin().await?;
    let Some((actor_stage, person)) = domain::principal(&mut tx, &s).await? else {
        return Ok("denied");
    };
    match domain::replay(&mut tx, &s, &actor_stage, &person, true).await? {
        domain::Replay::Same => return Ok("enabled"),
        domain::Replay::Conflict => return Ok("conflict"),
        domain::Replay::Fresh => {}
    }
    let before = domain::route(&mut tx, &s.namespace, &s.group).await?;
    drop(tx);
    let online = topology(inner);
    if online.get(&s.bot).copied() != Some(s.session as u64) {
        return Ok("conflict");
    }
    let candidates = eligible(inner, &online).await?;
    // An unpinned configured group is first the designated ingress's.
    let pin = before
        .as_ref()
        .and_then(|(stage, _, _)| stage.as_ref())
        .and_then(|stage| {
            inner
                .bots
                .iter()
                .find(|(_, e)| e.stage == *stage)
                .map(|(id, _)| id.as_str())
        })
        .or_else(|| {
            inner
                .groups
                .contains_key(&s.group)
                .then_some(inner.designated.as_str())
        });
    let mut remaining = candidates.clone();
    let mut found = Vec::new();
    if let Some(pin) = pin
        && let Some(generation) = remaining.remove(pin)
    {
        let primary = Topology::from([(pin.to_owned(), generation)]);
        found = members(inner, &primary, &s.group).await?;
    }
    if found.is_empty() {
        found = members(inner, &remaining, &s.group).await?;
    }
    let chosen = match found.as_slice() {
        [one] => one,
        [] => return Ok("unavailable"),
        _ => return Ok("ambiguous"),
    };
    if chosen != &s.bot {
        return Ok("not_ingest");
    }
    // Serialize only the final topology check and local writer commit with socket replacement.
    let _pin = inner.topology.read().await;
    if topology(inner) != online {
        return Ok("conflict");
    }
    let stages = candidates
        .keys()
        .map(|id| inner.bots[id].stage.clone())
        .collect();
    let result = inner
        .store
        .write(Mutation::RecoverGroup(Box::new(Recovery {
            source: s,
            actor_stage,
            person,
            before,
            online_stages: online
                .keys()
                .map(|id| inner.bots[id].stage.clone())
                .collect(),
            eligible_stages: stages,
        })))
        .await?;
    Ok(match result.as_str() {
        Some("enabled") => "enabled",
        Some("denied") => "denied",
        _ => "conflict",
    })
}

/// Switch a group off. Only the Bot that owns its route answers: the pinned Bot, else the
/// designated ingress of a configured group.
async fn disable(inner: &Inner, s: Source) -> Result<&'static str> {
    let before = {
        let mut reader = inner.store.readers().acquire().await?;
        domain::route(&mut reader, &s.namespace, &s.group).await?
    };
    let owner = match before.as_ref().and_then(|(stage, _, _)| stage.as_ref()) {
        Some(stage) => inner
            .bots
            .iter()
            .find(|(_, b)| b.stage == *stage)
            .map(|(id, _)| id.as_str()),
        None => inner
            .groups
            .contains_key(&s.group)
            .then_some(inner.designated.as_str()),
    };
    if owner != Some(s.bot.as_str()) {
        return Ok("not_ingest");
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

pub(super) async fn handle(
    inner: Arc<Inner>,
    bot: String,
    session: u64,
    packet: Value,
    control: Control,
) {
    // Personal or synthetic envelopes never acquire a native group control target.
    if packet["message_type"] != "group" {
        return;
    }
    let (Some(group), Some(sender), Some(message), Some(occurred)) = (
        domain::number(&packet["group_id"]),
        user(&packet["user_id"]),
        id(&packet["message_id"]),
        packet["time"].as_i64().and_then(|n| n.checked_mul(1000)),
    ) else {
        return;
    };
    let Some(group_id) = group.parse::<i64>().ok().filter(|id| *id > 0) else {
        return;
    };
    if inner.bots.contains_key(&sender) || packet["sender"]["is_bot"] == true {
        return;
    }
    let source = Source {
        namespace: inner.namespace.clone(),
        group: group.clone(),
        bot: bot.clone(),
        stage: inner.bots[&bot].stage.clone(),
        sender,
        native: message,
        occurred,
        session: session as i64,
    };
    let text = match allowed(&inner, &source, control).await {
        Ok(None) => {
            let (label, result) = match control {
                Control::Enable => ("group recovery", recover(&inner, source).await),
                Control::Disable => ("group control", disable(&inner, source).await),
            };
            let result = result.unwrap_or("unavailable");
            if result == "not_ingest" {
                return;
            }
            format!("{label}: {result}")
        }
        Ok(Some(refusal)) if !refusal.is_empty() => refusal.to_owned(),
        // Refused and said so before, or not counted: nothing is switched.
        _ => return,
    };
    if let Some(peer) = inner
        .active
        .lock()
        .unwrap()
        .get(&bot)
        .filter(|p| p.session == session)
    {
        let payload = json!({"action":"send_group_msg","params":{"group_id":group_id,"message":text},
            "echo":format!("control-{session}-{}",inner.next.fetch_add(1,Ordering::Relaxed))});
        let _ = peer.tx.try_send(payload.to_string());
    }
}
