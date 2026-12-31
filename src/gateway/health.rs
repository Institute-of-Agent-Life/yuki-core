//! How each platform is, for the public and the administrator's health answers (upstream `gateway/health.py`).
use crate::{Result, host::personal::credentials::stamp, store::Store};
use serde_json::{Value, json};
use std::collections::BTreeMap;

/// What a gateway says of itself.
#[derive(Clone, Copy, Default)]
pub(crate) struct Owner {
    pub enabled: bool,
    pub running: bool,
    pub healthy: Option<bool>,
    pub error: Option<&'static str>,
    /// When its platform was last well, in seconds.
    pub success: Option<i64>,
}

#[derive(Default)]
pub(crate) struct Platform {
    enabled: bool,
    running: bool,
    healthy: Option<bool>,
    pub connected: bool,
    pub owner: Option<Owner>,
    accounts: Vec<Value>,
}

impl Platform {
    /// What anybody may read.
    pub(crate) fn summary(&self) -> Value {
        json!({"enabled":self.enabled,"running":self.running,"healthy":self.healthy})
    }

    /// Whether its gateway is on and says that it is not well. One that is only not connected yet is not.
    pub(crate) fn failing(&self) -> bool {
        self.owner
            .is_some_and(|owner| owner.enabled && owner.healthy == Some(false))
    }

    pub(crate) fn error(&self) -> Option<&'static str> {
        self.owner.and_then(|owner| owner.error)
    }

    /// What an administrator reads.
    pub(crate) fn detail(&self) -> Result<Value> {
        let mut detail = self.summary();
        detail["connected"] = json!(self.connected);
        detail["last_error_category"] = json!(self.error());
        let success = self.owner.and_then(|owner| owner.success);
        detail["last_success_at"] = json!(success.map(stamp).transpose()?);
        detail["accounts"] = json!(self.accounts);
        Ok(detail)
    }
}

/// Every platform a Bot was registered on, a gateway is installed for, and QQ, whose gateway is the core's own. Reads the connection
/// that is kept for health, which no report holds up.
pub(crate) async fn platforms(store: &Store) -> Result<BTreeMap<String, Platform>> {
    let bots: Vec<(String, String, String, String, bool)> = sqlx::query_as(
        "SELECT s.id,a.platform,a.native,coalesce(s.display_name,''),s.status='active'
         FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE s.kind='self' ORDER BY a.native",
    )
    .fetch_all(store.probes())
    .await?;
    let installed: Vec<(String, Option<String>, bool, bool)> = sqlx::query_as(
        "SELECT platform,bot_stage,enabled,online FROM host_installations WHERE platform IS NOT NULL",
    )
    .fetch_all(store.probes())
    .await?;
    let qq = store.host.as_ref().map(|host| &host.qq);
    let mut connected = qq.map(|qq| qq.stages()).unwrap_or_default();
    let mut found: BTreeMap<String, Platform> = BTreeMap::new();
    for (platform, stage, enabled, online) in installed {
        let online = enabled && online;
        let place = found.entry(platform).or_default();
        place.connected |= online;
        let owner = place.owner.get_or_insert_default();
        owner.enabled |= enabled;
        owner.running |= online;
        owner.healthy = owner.enabled.then_some(owner.running);
        connected.extend(stage.filter(|_| online));
    }
    let place = found.entry("qq".into()).or_default();
    if let Some(qq) = qq {
        place.connected |= qq.connected();
        place.owner = qq.health().or(place.owner);
    }
    let mut enabled_bots: BTreeMap<String, bool> = BTreeMap::new();
    for (stage, platform, native, name, active) in bots {
        let live = connected.contains(&stage);
        let place = found.entry(platform.clone()).or_default();
        if live {
            place.accounts.push(
                json!({"presence_id":stage,"external_account_id":native,"display_name":name}),
            );
        }
        if active {
            *enabled_bots.entry(platform).or_default() |= live;
        }
    }
    for (platform, place) in &mut found {
        (place.enabled, place.running, place.healthy) = match place.owner {
            Some(owner) => (owner.enabled, owner.running, owner.healthy),
            // Without a gateway that speaks for itself it is as well as its Bots are connected.
            None => {
                let live = enabled_bots.get(platform).copied();
                (live.is_some(), live == Some(true), live)
            }
        };
    }
    Ok(found)
}
