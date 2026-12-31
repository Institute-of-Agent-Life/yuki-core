//! The self-reflection of the memory plugin.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config};
use std::path::Path;

pub(crate) struct Settings {
    timezone: Option<String>,
    daily_calls: Option<u32>,
    quiet_seconds: Option<u32>,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("SELF_MEMORY_ENABLED", &["true"]),
        Unsupported("MEMORY_SELF_REFLECTION_ENABLED", &["true"]),
        Unsupported("MEMORY_SELF_REFLECTION_POLL_SECONDS", &["60"]),
        Unsupported("MEMORY_SELF_REFLECTION_EVENT_THRESHOLD", &["50"]),
        Unsupported("MEMORY_SELF_REFLECTION_CHARACTER_THRESHOLD", &["8000"]),
        Unsupported("MEMORY_SELF_REFLECTION_MAX_WAIT_SECONDS", &["28800"]),
        Unsupported("MEMORY_SELF_REFLECTION_MAX_EVENTS", &["200"]),
        Unsupported("MEMORY_SELF_REFLECTION_MAX_CHARACTERS", &["16000"]),
        Unsupported("MEMORY_SELF_REFLECTION_MAX_OUTPUT_TOKENS", &["32768"]),
        Unsupported("MEMORY_SELF_REFLECTION_TIMEOUT_SECONDS", &["180"]),
        Unsupported("MEMORY_SELF_REFLECTION_TOOL_RECEIPT_CHARACTERS", &["2000"]),
        Unsupported("MEMORY_SELF_REFLECTION_TOOL_RECEIPT_RETENTION_DAYS", &["7"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        Ok(Self {
            timezone: super::context::timezone(env, "MEMORY_SELF_REFLECTION_TIMEZONE")?,
            daily_calls: env
                .integer(
                    "MEMORY_SELF_REFLECTION_MAX_DAILY_CALLS",
                    1..=i64::from(u32::MAX),
                )?
                .map(u32::try_from)
                .transpose()?,
            // The Host counts whole seconds, so a fraction waits for the next one.
            quiet_seconds: env
                .number(
                    "MEMORY_SELF_REFLECTION_QUIET_SECONDS",
                    "of at least 0",
                    |seconds| (0.0..=f64::from(u32::MAX)).contains(&seconds),
                )?
                .map(|seconds| seconds.ceil() as u32),
        })
    }
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        if self.timezone.is_some() || self.daily_calls.is_some() || self.quiet_seconds.is_some() {
            config.reflection_budget.get_or_insert_default().replace(
                &self.timezone,
                self.daily_calls,
                self.quiet_seconds,
            );
        }
        Ok(())
    }
}
