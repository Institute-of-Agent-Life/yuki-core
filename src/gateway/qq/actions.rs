use super::Hub;
use crate::Result;
use serde_json::{Value, json};
use std::{sync::atomic::Ordering, time::Duration};
use tokio::sync::oneshot;

/// A request refused before its frame was queued for the socket: nothing of it left the process.
#[derive(Debug)]
pub struct NotEnqueued(&'static str);
impl std::fmt::Display for NotEnqueued {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for NotEnqueued {}

impl Hub {
    pub fn reply_limits(&self) -> crate::social::split::Limits {
        crate::settings::get()
            .qq
            .reply(self.inner().map(|inner| inner.reply).unwrap_or_default())
    }
    pub fn session(&self, stage: &str) -> Option<u64> {
        let inner = self.inner()?;
        inner
            .active
            .lock()
            .unwrap()
            .iter()
            .find(|(bot, _)| inner.stage(bot) == stage)
            .map(|(_, p)| p.session)
    }
    /// Echo and response belong to one authenticated socket generation. A broken socket
    /// drops just its own waiters and never redirects an operation to a replacement bot.
    pub async fn request(&self, stage: &str, action: &str, params: Value) -> Result<Value> {
        self.request_bound(stage, action, params, None).await
    }

    pub async fn request_bound(
        &self,
        stage: &str,
        action: &str,
        params: Value,
        binding: Option<(u64, &str)>,
    ) -> Result<Value> {
        self.request_within(stage, action, params, binding, Duration::from_secs(3))
            .await
    }

    pub(super) async fn request_within(
        &self,
        stage: &str,
        action: &str,
        params: Value,
        binding: Option<(u64, &str)>,
        wait: Duration,
    ) -> Result<Value> {
        let inner = self.inner().ok_or(NotEnqueued("QQ not configured"))?;
        let bot = inner
            .bot_of(stage)
            .ok_or(NotEnqueued("original receiver unavailable"))?;
        let reply = {
            let mut active = inner.active.lock().unwrap();
            let peer = active
                .get_mut(bot)
                .ok_or(NotEnqueued("original receiver offline"))?;
            peer.probes.retain(|_, tx| !tx.is_closed());
            if peer.probes.len() >= 32 {
                return Err(NotEnqueued("receiver busy").into());
            }
            let echo = if let Some((session, echo)) = binding {
                if peer.session != session {
                    return Err(NotEnqueued("original connection replaced").into());
                }
                echo.to_owned()
            } else {
                format!(
                    "rpc-{}-{}",
                    peer.session,
                    inner.next.fetch_add(1, Ordering::Relaxed)
                )
            };
            let (tx, rx) = oneshot::channel();
            peer.tx
                .try_send(json!({"action":action,"params":params,"echo":echo}).to_string())
                .map_err(|_| NotEnqueued("receiver queue unavailable"))?;
            peer.probes.insert(echo, tx);
            rx
        };
        Ok(tokio::time::timeout(wait, reply).await??)
    }
}
