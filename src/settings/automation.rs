//! Scheduled tasks.
use super::{Env, Family, Unsupported};
use crate::Result;
use std::time::Duration;

pub(crate) struct Settings {
    /// Off, no task is created and none starts. One already running still ends.
    pub(crate) enabled: bool,
    /// How often due tasks are looked for.
    pub(crate) poll: Option<Duration>,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        // An occurrence is admitted in one transaction, so no worker holds a lease on it.
        Unsupported("AUTOMATION_LEASE_SECONDS", &["120"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        Ok(Self {
            enabled: env.boolean("AUTOMATION_ENABLED")?.unwrap_or(true),
            poll: env
                .number("AUTOMATION_POLL_SECONDS", "above 0", |seconds| {
                    seconds > 0.0 && Duration::try_from_secs_f64(seconds).is_ok()
                })?
                .map(Duration::from_secs_f64)
                .or(Some(Duration::from_secs(2))),
        })
    }
}
