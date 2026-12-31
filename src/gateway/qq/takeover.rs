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
use std::{
    collections::BTreeSet,
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
};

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

/// The assignments of the Bots that are connected.
fn present(inner: &Inner) -> Vec<String> {
    let active = topology(inner);
    let mut stages: Vec<String> = active
        .keys()
        .filter(|bot| inner.bots.contains_key(*bot))
        .map(|bot| inner.stage(bot))
        .collect();
    stages.sort();
    stages
}

/// Give people a first contact that is online. When a Bot comes or goes meanwhile nothing is written: that change has
/// everything looked at again.
async fn contacts(inner: &Inner, online: Vec<String>) -> Result<()> {
    let listed = serde_json::to_string(&online)?;
    let moved = {
        let mut reader = inner.store.readers().acquire().await?;
        takeover::people(&mut reader, &listed).await?
    };
    if moved.is_empty() {
        return Ok(());
    }
    let _pin = inner.topology.read().await;
    if present(inner) == online {
        inner
            .store
            .write(Mutation::TakeContacts(listed, moved))
            .await?;
    }
    Ok(())
}

async fn reconcile(inner: &Inner) -> Result<()> {
    let online = present(inner);
    if online.is_empty() {
        return Ok(());
    }
    contacts(inner, online).await?;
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
    // Bots that come and go all the time leave the group as it is.
    for _ in 0..3 {
        if settled(inner, group).await? {
            break;
        }
    }
    Ok(())
}

/// Ask who is in a group and let the one Bot that is take it. False when a Bot came or went before it was written: the
/// answers were of other connections, and a Bot that is back may be the one the group has.
async fn settled(inner: &Inner, group: &str) -> Result<bool> {
    let Some((before, bot)) = routed(inner, group).await? else {
        return Ok(true);
    };
    let connected = topology(inner);
    let mut others = eligible(inner, &connected).await?;
    let present = bot.and_then(|bot| others.remove(&bot).map(|session| (bot, session)));
    if others.is_empty() {
        return Ok(true);
    }
    if let Some(present) = present
        && !members(inner, &Topology::from([present]), group, "route")
            .await?
            .is_empty()
    {
        return Ok(true);
    }
    let found = members(inner, &others, group, "route").await?;
    let winner = match found.as_slice() {
        [] => return Ok(true),
        [one] => Some(one),
        _ => None,
    };
    let _pin = inner.topology.read().await;
    if topology(inner) != connected {
        return Ok(false);
    }
    let _taking = Taking::new(&inner.takeovers);
    inner
        .store
        .write(Mutation::TakeGroup(Box::new(Takeover {
            namespace: inner.namespace.clone(),
            group: group.to_owned(),
            before,
            winner: winner.map(|one| inner.stage(one)),
        })))
        .await?;
    Ok(true)
}

/// Counts a takeover when its write begins and when it ends, so the count is odd while one is written.
struct Taking<'a>(&'a AtomicU64);

impl<'a> Taking<'a> {
    fn new(count: &'a AtomicU64) -> Self {
        count.fetch_add(1, Ordering::SeqCst);
        Self(count)
    }
}

impl Drop for Taking<'_> {
    fn drop(&mut self) {
        self.0.fetch_add(1, Ordering::SeqCst);
    }
}

/// The takeovers so far.
pub(super) fn count(inner: &Inner) -> u64 {
    inner.takeovers.load(Ordering::SeqCst)
}

/// Whether this Bot is the one that hears a group.
pub(super) async fn heard(inner: &Inner, bot: &str, group: &str) -> bool {
    matches!(routed(inner, group).await, Ok(Some((_, Some(owner)))) if owner == bot)
}

/// Whether a message this Bot was not the one to hear may still be its: nobody is there to hear the group, or a group
/// changed hands since `before` was counted, just before the message was read.
pub(super) async fn missed(inner: &Inner, bot: &str, packet: &Value, before: u64) -> bool {
    orphan(inner, bot, packet).await
        || packet["message_type"] == "group"
            && packet["post_type"] == "message"
            && (before % 2 == 1 || count(inner) != before)
}

/// Whether this is a message of a group whose Bot is gone, heard by another one.
async fn orphan(inner: &Inner, bot: &str, packet: &Value) -> bool {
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
