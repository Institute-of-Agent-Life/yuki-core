//! Scheduled tasks.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("AUTOMATION_ENABLED", &["true"]),
        Unsupported("AUTOMATION_POLL_SECONDS", &["2"]),
        Unsupported("AUTOMATION_LEASE_SECONDS", &["120"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
