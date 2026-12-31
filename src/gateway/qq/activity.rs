use super::{Inner, Peer};
use crate::Result;
use serde_json::{Value, json};
use sqlx::Row;
use std::{
    collections::{BTreeMap, HashSet},
    sync::atomic::Ordering,
    time::Duration,
};

pub(super) struct Leases {
    user: i64,
    holders: HashSet<String>,
}
fn send(inner: &Inner, peer: &mut Peer, user: i64, enabled: bool) {
    let echo = format!(
        "typing-{}-{}",
        peer.session,
        inner.next.fetch_add(1, Ordering::Relaxed)
    );
    // Lost UI receipts must not block later turns or grow memory indefinitely.
    if peer.echoes.len() >= 32 {
        peer.echoes.clear();
    }
    let action = json!({"action":"set_input_status","params":{"user_id":user,"event_type":i32::from(enabled)},"echo":echo});
    if peer.tx.try_send(action.to_string()).is_ok() {
        peer.echoes.insert(echo);
    }
}

async fn current_user(inner: &Inner, entry: &str) -> Result<Option<i64>> {
    let native:Option<String>=sqlx::query_scalar("SELECT a.native FROM entries e JOIN assignments s ON e.actor_stage=s.id
       JOIN accounts a ON a.id=s.account_id JOIN assignments b ON b.id=e.bot_stage
       JOIN persons p ON p.id=s.original_person JOIN persons r ON r.id=coalesce(p.current_root,p.id)
       WHERE e.id=? AND e.closed_at IS NULL AND s.status='active' AND b.status='active' AND p.enabled AND r.enabled")
       .bind(entry).fetch_optional(inner.store.readers()).await?;
    Ok(native.map(|id| id.parse()).transpose()?)
}

pub(super) async fn refresh(inner: &Inner, bot: &str, session: u64) {
    let keys: Vec<_> = inner
        .active
        .lock()
        .unwrap()
        .get(bot)
        .filter(|p| p.session == session)
        .map(|p| p.leases.keys().cloned().collect())
        .unwrap_or_default();
    for entry in keys {
        let user = current_user(inner, &entry).await.ok().flatten();
        let mut active = inner.active.lock().unwrap();
        let Some(peer) = active.get_mut(bot).filter(|p| p.session == session) else {
            return;
        };
        if !peer.leases.contains_key(&entry) {
            continue;
        }
        if let Some(user) = user {
            send(inner, peer, user, true);
        } else {
            peer.leases.remove(&entry);
        }
    }
}

pub(super) async fn change(inner: &Inner, event: i64, lease: String, begin: bool) -> Result<Value> {
    let event=sqlx::query("SELECT e.entry_id,e.bot_stage,entry.scope FROM events e JOIN entries entry ON entry.id=e.entry_id WHERE e.id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)")
        .bind(event).fetch_one(inner.store.readers()).await?;
    let stage: String = event.try_get("bot_stage")?;
    let Some((bot, _)) = inner
        .bots
        .iter()
        .find(|(_, b)| b.stage == stage && b.typing_private)
    else {
        return Ok(json!({"supported":false}));
    };
    if event.try_get::<String, _>("scope")? != "private" {
        return Ok(json!({"supported":false}));
    }
    let entry: String = event.try_get("entry_id")?;
    let user = current_user(inner, &entry).await?;
    let current_is_valid = user.is_some();
    let mut active = inner.active.lock().unwrap();
    let Some(peer) = active.get_mut(bot) else {
        return Ok(json!({"supported":true,"online":false}));
    };
    if begin {
        let user = user.ok_or("typing route closed")?;
        let state = peer.leases.entry(entry).or_insert_with(|| Leases {
            user,
            holders: HashSet::new(),
        });
        let start = state.holders.is_empty();
        state.holders.insert(lease);
        if start {
            send(inner, peer, user, true)
        }
    } else {
        release(inner, peer, &entry, &lease, current_is_valid);
    }
    Ok(json!({"supported":true,"online":true}))
}

fn release(inner: &Inner, peer: &mut Peer, entry: &str, lease: &str, valid: bool) {
    let Some(state) = peer.leases.get_mut(entry) else {
        return;
    };
    state.holders.remove(lease);
    if state.holders.is_empty() {
        let user = state.user;
        peer.leases.remove(entry);
        if valid {
            send(inner, peer, user, false);
        }
    }
}

/// The message a turn answers in a private chat: its own, or the one its Work was started by. None for a turn
/// without one, and for a group, where QQ shows no typing.
async fn answered(inner: &Inner, execution: &str) -> Result<Option<(i64, String)>> {
    Ok(sqlx::query_as(
        "SELECT e.id,e.entry_id FROM executions x LEFT JOIN work_nodes w ON w.id=x.work_id
         JOIN executions o ON o.id=CASE WHEN x.source IS NULL THEN w.owner_execution ELSE x.id END
         JOIN events e ON e.id=o.source JOIN entries d ON d.id=e.entry_id AND d.scope='private'
         WHERE x.id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)",
    )
    .bind(execution)
    .fetch_optional(inner.store.readers())
    .await?)
}

/// While a Main turn runs, its private chat with this Bot shows the Bot typing (upstream
/// `ProcessingStatusService`): turns that overlap share one lease, and the last to end stops it. Runs
/// beside the Bot's connection, never returns, and holds up neither the turn nor the messages.
pub(super) async fn follow(inner: &Inner, bot: &str) {
    let mut live = inner.store.active_turns.subscribe();
    let mut retry = tokio::time::interval(Duration::from_secs(2));
    retry.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    // The turns looked at, each with the entry it holds a lease of.
    let mut known: BTreeMap<String, Option<String>> = BTreeMap::new();
    loop {
        tokio::select! {
            changed = live.changed() => if changed.is_err() {
                return std::future::pending().await;
            },
            _ = retry.tick() => {}
        }
        let running: Vec<String> = live.borrow_and_update().keys().cloned().collect();
        let over: Vec<String> = known
            .keys()
            .filter(|turn| !running.contains(turn))
            .cloned()
            .collect();
        for turn in over {
            let Some(entry) = known.remove(&turn).flatten() else {
                continue;
            };
            let valid = matches!(current_user(inner, &entry).await, Ok(Some(_)));
            if let Some(peer) = inner.active.lock().unwrap().get_mut(bot) {
                release(inner, peer, &entry, &turn, valid);
            }
        }
        for turn in running {
            if known.contains_key(&turn) {
                continue;
            }
            let held = match answered(inner, &turn).await {
                Ok(Some((event, entry))) => match change(inner, event, turn.clone(), true).await {
                    // Not connected yet: the next look tries again.
                    Ok(told) if told["online"] == false => continue,
                    Ok(told) => (told["supported"] == true).then_some(entry),
                    Err(_) => None,
                },
                Ok(None) => None,
                Err(_) => continue,
            };
            known.insert(turn, held);
        }
    }
}
