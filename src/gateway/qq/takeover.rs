//! When a Bot connects or goes, each group it leaves behind goes to the one other Bot that is online and in it, as
//! upstream's `RouteMonitor` has it. A Bot that is only away keeps its groups; a question the platform does not answer
//! changes nothing.
use super::{
    GroupPolicy, Inner, frame,
    recovery::{Topology, eligible, members, owner, topology},
};
use crate::{
    Result,
    ingress::{
        group_recovery::{self as domain, number},
        takeover::{self, Takeover},
    },
    store::Mutation,
};
use serde_json::{Value, json};
use std::{collections::BTreeSet, sync::Arc};

/// A Bot connected or went. The answers come over the connections, so nothing that reads one waits for this.
pub(super) fn changed(inner: &Arc<Inner>) {
    let inner = inner.clone();
    tokio::spawn(async move {
        let _turn = inner.routing.lock().await;
        if let Err(error) = reconcile(&inner).await {
            eprintln!(
                "{}",
                json!({"notice":"QQ routes stay as they are","detail":error.to_string()})
            );
        }
    });
}

async fn reconcile(inner: &Inner) -> Result<()> {
    let online: Vec<&str> = {
        let active = topology(inner);
        inner
            .bots
            .iter()
            .filter(|(bot, _)| active.contains_key(*bot))
            .map(|(_, bot)| bot.stage.as_str())
            .collect()
    };
    if online.is_empty() {
        return Ok(());
    }
    let online = serde_json::to_string(&online)?;
    let moved = {
        let mut reader = inner.store.readers().acquire().await?;
        takeover::people(&mut reader, &online).await?
    };
    if !moved.is_empty() {
        inner.store.write(Mutation::TakeContacts(online)).await?;
    }
    let mut groups: BTreeSet<String> = sqlx::query_scalar::<_, String>(
        "SELECT native_group FROM recovered_groups WHERE namespace=? AND enabled AND NOT paused AND stage IS NOT NULL",
    )
    .bind(&inner.namespace)
    .fetch_all(inner.store.readers())
    .await?
    .into_iter()
    .collect();
    groups.extend(
        inner
            .groups
            .iter()
            .filter(|(_, policy)| !matches!(policy, GroupPolicy::Paused))
            .map(|(group, _)| group.clone()),
    );
    for group in groups {
        space(inner, &group).await?;
    }
    Ok(())
}

/// The route of a group that is on and that no administrator has to enable first, and its Bot.
async fn routed(
    inner: &Inner,
    group: &str,
) -> Result<Option<(Option<domain::Route>, Option<String>)>> {
    // Several Bots hear a shared group by design.
    if inner.shared.as_ref().is_some_and(|s| s.space == group) {
        return Ok(None);
    }
    let mut reader = inner.store.readers().acquire().await?;
    let route = domain::route(&mut reader, &inner.namespace, group).await?;
    let on = match &route {
        Some((stage, _, enabled)) => {
            *enabled && (stage.is_some() || inner.groups.contains_key(group))
        }
        None => !matches!(inner.groups.get(group), None | Some(GroupPolicy::Paused)),
    };
    if !on || takeover::paused(&mut reader, &inner.namespace, group).await? {
        return Ok(None);
    }
    let bot = owner(inner, group, &route).map(str::to_owned);
    Ok(Some((route, bot)))
}

async fn space(inner: &Inner, group: &str) -> Result<()> {
    let Some((before, bot)) = routed(inner, group).await? else {
        return Ok(());
    };
    let online = eligible(inner, &topology(inner)).await?;
    let mut others = online.clone();
    let present = bot.and_then(|bot| others.remove(&bot).map(|session| (bot, session)));
    if others.is_empty() {
        return Ok(());
    }
    if let Some(present) = present
        && !members(inner, &Topology::from([present]), group, "route")
            .await?
            .is_empty()
    {
        return Ok(());
    }
    let found = members(inner, &others, group, "route").await?;
    let winner = match found.as_slice() {
        [] => return Ok(()),
        [one] => Some(one),
        _ => None,
    };
    // As in a recovery, the proof is of the winner's connection.
    let _pin = inner.topology.read().await;
    if winner.is_some_and(|one| topology(inner).get(one) != online.get(one)) {
        return Ok(());
    }
    inner
        .store
        .write(Mutation::TakeGroup(Box::new(Takeover {
            namespace: inner.namespace.clone(),
            group: group.to_owned(),
            before,
            winner: winner.map(|one| inner.bots[one].stage.clone()),
        })))
        .await?;
    Ok(())
}

/// Whether this Bot is the one that hears a group.
pub(super) async fn heard(inner: &Inner, bot: &str, group: &str) -> bool {
    matches!(routed(inner, group).await, Ok(Some((_, Some(owner)))) if owner == bot)
}

/// Whether this is a message of a group whose Bot is gone, heard by another one.
pub(super) async fn orphan(inner: &Inner, bot: &str, packet: &Value) -> bool {
    if packet["post_type"] != "message" || packet["message_type"] != "group" {
        return false;
    }
    let Some(group) = number(&packet["group_id"]) else {
        return false;
    };
    match routed(inner, &group).await {
        Ok(Some((_, owner))) => {
            owner.is_none_or(|owner| owner != bot && !topology(inner).contains_key(&owner))
        }
        _ => false,
    }
}

/// Upstream decides who hears a group with each message of it: the one that came while nobody did is admitted, if
/// this Bot is the one to hear it now.
pub(super) async fn late(inner: Arc<Inner>, bot: String, packet: Value) {
    let _turn = inner.routing.lock().await;
    if orphan(&inner, &bot, &packet).await
        && let Some(group) = number(&packet["group_id"])
    {
        let _ = space(&inner, &group).await;
    }
    let _ = frame::receive(&inner, &bot, &packet, false).await;
}
