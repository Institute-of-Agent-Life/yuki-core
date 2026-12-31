//! Typing in a private chat, for as long as turns answer it (upstream `services/processing_status.py`).
use super::Inner;
use crate::Result;
use serde_json::{Value, json};
use sqlx::Row;
use std::{
    collections::{BTreeMap, HashSet},
    sync::{Arc, atomic::Ordering},
    time::Duration,
};
use tokio::{
    sync::{oneshot, watch},
    time::timeout,
};

/// How long QQ shows a status it is not told again, and so how long an answer to one is waited for.
const REFRESH: Duration = Duration::from_secs(4);

/// The status of one private chat, shared by the turns that overlap.
pub(super) struct Lease {
    holders: HashSet<String>,
    over: watch::Sender<bool>,
    /// Resolves when the platform has been told everything about this one.
    done: Option<oneshot::Receiver<()>>,
}

struct Status {
    inner: Arc<Inner>,
    bot: String,
    session: u64,
    entry: String,
    user: i64,
}

impl Status {
    async fn valid(&self) -> bool {
        matches!(current_user(&self.inner, &self.entry).await, Ok(Some(user)) if user == self.user)
    }

    /// Whether the platform took a start or a stop in time. One it did not is logged, without what it answered.
    async fn tell(&self, typing: bool, phase: &str) -> bool {
        let Err(reason) = self.ask(typing).await else {
            return true;
        };
        eprintln!(
            "{}",
            json!({"error":"typing status failed","phase":phase,"reason":reason})
        );
        false
    }

    async fn ask(&self, typing: bool) -> std::result::Result<(), &'static str> {
        let answer = {
            let mut active = self.inner.active.lock().unwrap();
            let Some(peer) = active
                .get_mut(&self.bot)
                .filter(|peer| peer.session == self.session)
            else {
                return Err("offline");
            };
            let echo = format!(
                "typing-{}-{}",
                peer.session,
                self.inner.next.fetch_add(1, Ordering::Relaxed)
            );
            // Answers that never come must not grow memory.
            if peer.echoes.len() >= 32 {
                peer.echoes.retain(|_, waiter| !waiter.is_closed());
            }
            let action = json!({"action":"set_input_status","params":{"user_id":self.user,"event_type":i32::from(typing)},"echo":echo});
            if peer.tx.try_send(action.to_string()).is_err() {
                return Err("offline");
            }
            let (waiter, answer) = oneshot::channel();
            peer.echoes.insert(echo, waiter);
            answer
        };
        match timeout(REFRESH, answer).await {
            Ok(Ok(packet)) if packet["status"] == "failed" => Err("refused"),
            Ok(Ok(_)) => Ok(()),
            Ok(Err(_)) => Err("offline"),
            Err(_) => Err("unanswered"),
        }
    }

    /// A start that is refused or not answered ends the status: it is stopped once and not started again while
    /// these turns run. `_done` tells the next status of the chat that the last stop is over.
    async fn run(
        self,
        previous: Option<oneshot::Receiver<()>>,
        mut over: watch::Receiver<bool>,
        _done: oneshot::Sender<()>,
    ) {
        if let Some(previous) = previous {
            let _ = previous.await;
        }
        let mut started = false;
        let mut phase = "start";
        // The connection dropped its lease, or its last turn ended.
        while self.valid().await && !*over.borrow() && over.has_changed().is_ok() {
            started = true;
            if !self.tell(true, phase).await
                || timeout(REFRESH, over.wait_for(|over| *over)).await.is_ok()
            {
                break;
            }
            phase = "refresh";
        }
        if started && self.valid().await {
            self.tell(false, "stop").await;
        }
        let mut active = self.inner.active.lock().unwrap();
        if let Some(peer) = active
            .get_mut(&self.bot)
            .filter(|peer| peer.session == self.session)
            && peer
                .leases
                .get(&self.entry)
                .is_some_and(|lease| lease.holders.is_empty())
        {
            peer.leases.remove(&self.entry);
        }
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

/// `session` is the one connection a turn is followed on; an operator's lease is of the live one.
pub(super) async fn change(
    inner: &Arc<Inner>,
    event: i64,
    lease: String,
    begin: bool,
    session: Option<u64>,
) -> Result<Value> {
    // An operator's holder is of one message. It is let go by what was taken, whatever became of the message since.
    let holder = match session {
        Some(_) => lease,
        None => format!("{event}/{lease}"),
    };
    if !begin {
        let mut active = inner.active.lock().unwrap();
        for peer in active.values_mut() {
            let held = peer
                .leases
                .iter()
                .find(|(_, lease)| lease.holders.contains(&holder))
                .map(|(entry, _)| entry.clone());
            if let Some(entry) = held {
                release(peer, &entry, &holder);
                return Ok(json!({"supported":true,"online":true}));
            }
        }
    }
    let event=sqlx::query("SELECT e.entry_id,e.bot_stage,entry.scope FROM events e JOIN entries entry ON entry.id=e.entry_id WHERE e.id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)")
        .bind(event).fetch_one(inner.store.readers()).await?;
    let stage: String = event.try_get("bot_stage")?;
    let Some(bot) = inner
        .bot_of(&stage)
        .filter(|bot| inner.bots[*bot].typing_private)
    else {
        return Ok(json!({"supported":false}));
    };
    if event.try_get::<String, _>("scope")? != "private" {
        return Ok(json!({"supported":false}));
    }
    let entry: String = event.try_get("entry_id")?;
    let user = current_user(inner, &entry).await?;
    let mut active = inner.active.lock().unwrap();
    let Some(peer) = active
        .get_mut(bot)
        .filter(|peer| session.is_none_or(|session| peer.session == session))
    else {
        return Ok(json!({"supported":true,"online":false}));
    };
    if !begin {
        return Ok(json!({"supported":true,"online":true}));
    }
    let user = user.ok_or("typing route closed")?;
    match peer.leases.get_mut(&entry) {
        Some(shared) if !shared.holders.is_empty() => {
            shared.holders.insert(holder);
        }
        earlier => {
            let previous = earlier.and_then(|lease| lease.done.take());
            let (over, watched) = watch::channel(false);
            let (finished, done) = oneshot::channel();
            let status = Status {
                inner: inner.clone(),
                bot: bot.to_owned(),
                session: peer.session,
                entry: entry.clone(),
                user,
            };
            peer.leases.insert(
                entry,
                Lease {
                    holders: HashSet::from([holder]),
                    over,
                    done: Some(done),
                },
            );
            tokio::spawn(status.run(previous, watched, finished));
        }
    }
    Ok(json!({"supported":true,"online":true}))
}

fn release(peer: &mut super::Peer, entry: &str, holder: &str) {
    let Some(lease) = peer.leases.get_mut(entry) else {
        return;
    };
    lease.holders.remove(holder);
    // One whose status has already ended, because a start was refused, has nobody left to tell.
    if lease.holders.is_empty() && lease.over.send(true).is_err() {
        peer.leases.remove(entry);
    }
}

/// The message a turn answers in a private chat with this Bot: its own, or the one its Work was started by. None for
/// a turn without one, and for a group, where QQ shows no typing.
async fn answered(inner: &Inner, stage: &str, execution: &str) -> Result<Option<(i64, String)>> {
    Ok(sqlx::query_as(
        "SELECT e.id,e.entry_id FROM executions x LEFT JOIN work_nodes w ON w.id=x.work_id
         JOIN executions o ON o.id=CASE WHEN x.source IS NULL THEN w.owner_execution ELSE x.id END
         JOIN events e ON e.id=o.source JOIN entries d ON d.id=e.entry_id AND d.scope='private'
         WHERE x.id=? AND e.bot_stage=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)",
    )
    .bind(execution)
    .bind(stage)
    .fetch_optional(inner.store.readers())
    .await?)
}

/// While a Main turn runs, its private chat with this Bot shows the Bot typing (upstream
/// `ProcessingStatusService`): turns that overlap share one lease, and the last to end stops it. Runs
/// beside the Bot's connection, never returns, and holds up neither the turn nor the messages. A Bot named in
/// `[qq]` has it when its `typing_private` says so.
pub(super) async fn follow(inner: &Arc<Inner>, bot: &str, session: u64) {
    if inner.bots.get(bot).is_none_or(|bot| !bot.typing_private) {
        return std::future::pending().await;
    }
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
            let mut active = inner.active.lock().unwrap();
            if let Some(peer) = active.get_mut(bot).filter(|peer| peer.session == session) {
                release(peer, &entry, &turn);
            }
        }
        for turn in running {
            if known.contains_key(&turn) {
                continue;
            }
            let held = match answered(inner, &inner.stage(bot), &turn).await {
                Ok(Some((event, entry))) => {
                    match change(inner, event, turn.clone(), true, Some(session)).await {
                        // Not connected yet: the next look tries again.
                        Ok(told) if told["online"] == false => continue,
                        Ok(told) => (told["supported"] == true).then_some(entry),
                        Err(_) => None,
                    }
                }
                Ok(None) => None,
                Err(_) => continue,
            };
            known.insert(turn, held);
        }
    }
}
