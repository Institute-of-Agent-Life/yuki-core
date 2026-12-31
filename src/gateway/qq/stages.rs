//! Which assignment each connected Bot speaks as. `[qq]` names one for good. An adopted Bot follows its
//! account: registered anew while it is connected, it goes on as the new assignment over the same socket.
use super::{GroupPolicy, Inner};
use crate::{Result, store::Mutation};
use serde_json::json;
use std::sync::{Arc, Weak};
use tokio::sync::broadcast::error::RecvError;

impl Inner {
    pub(super) fn stage(&self, bot: &str) -> String {
        self.stages.lock().unwrap()[bot].clone()
    }

    pub(super) fn bot_of(&self, stage: &str) -> Option<&str> {
        let stages = self.stages.lock().unwrap();
        self.bots
            .keys()
            .find(|bot| stages[*bot] == stage)
            .map(String::as_str)
    }

    /// The receivers and configured groups of this gateway, under the assignments of now.
    pub(super) fn participation(&self) -> Mutation {
        let stages = self.stages.lock().unwrap();
        let designated = &stages[&self.designated];
        Mutation::ParticipationQq(
            stages.values().cloned().collect(),
            self.groups
                .iter()
                .map(|(group, policy)| {
                    (
                        self.namespace.clone(),
                        group.clone(),
                        designated.clone(),
                        !matches!(policy, GroupPolicy::Paused),
                    )
                })
                .collect(),
        )
    }

    /// Write down which Bots are connected. A merge keeps only a place that can be written to now.
    pub(super) async fn publish(&self) -> Result<()> {
        let _turn = self.publishing.lock().await;
        let connected: Vec<String> = self.active.lock().unwrap().keys().cloned().collect();
        let stages = connected.iter().map(|bot| self.stage(bot)).collect();
        self.store.write(Mutation::QqConnections(stages)).await?;
        Ok(())
    }

    pub(super) async fn published(&self) {
        if let Err(error) = self.publish().await {
            eprintln!(
                "{}",
                json!({"error":"QQ connection not written down","detail":error.to_string()})
            );
        }
    }

    async fn repin(&self) -> Result<()> {
        let current: Vec<(String, String)> = sqlx::query_as(
            "SELECT a.native,s.id FROM assignments s JOIN accounts a ON a.id=s.account_id
             WHERE s.kind='self' AND s.status='active' AND a.platform='qq' AND a.namespace=?",
        )
        .bind(&self.namespace)
        .fetch_all(self.store.readers())
        .await?;
        let mut changed = false;
        {
            let mut stages = self.stages.lock().unwrap();
            for (bot, stage) in current {
                if let Some(held) = stages.get_mut(&bot)
                    && *held != stage
                {
                    *held = stage;
                    changed = true;
                }
            }
        }
        if changed {
            self.store.write(self.participation()).await?;
            self.publish().await?;
        }
        Ok(())
    }
}

/// Ends with the gateway.
pub(super) fn follow(inner: &Arc<Inner>) {
    let mut commits = inner.store.subscribe_commits();
    let inner: Weak<Inner> = Arc::downgrade(inner);
    tokio::spawn(async move {
        loop {
            if matches!(commits.recv().await, Err(RecvError::Closed)) {
                return;
            }
            let Some(inner) = inner.upgrade() else {
                return;
            };
            if let Err(error) = inner.repin().await {
                eprintln!(
                    "{}",
                    json!({"error":"QQ Bot assignment not followed","detail":error.to_string()})
                );
            }
        }
    });
}
