//! The self-reflection of the memory plugin.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config};
use std::{path::Path, time::Duration};

pub(crate) struct Settings {
    timezone: Option<String>,
    daily_calls: Option<u32>,
    quiet_seconds: Option<u32>,
    /// Off, Yuki's own memories are neither searched, read nor written.
    pub(crate) self_memory: bool,
    /// Off, no model is asked to reflect.
    pub(crate) enabled: bool,
    /// For one reflection request. Unset, what every auxiliary request has.
    pub(crate) timeout: Option<Duration>,
    pub(crate) max_output: Option<i64>,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("MEMORY_SELF_REFLECTION_POLL_SECONDS", &["60"]),
        Unsupported("MEMORY_SELF_REFLECTION_EVENT_THRESHOLD", &["50"]),
        Unsupported("MEMORY_SELF_REFLECTION_CHARACTER_THRESHOLD", &["8000"]),
        Unsupported("MEMORY_SELF_REFLECTION_MAX_WAIT_SECONDS", &["28800"]),
        Unsupported("MEMORY_SELF_REFLECTION_MAX_EVENTS", &["200"]),
        Unsupported("MEMORY_SELF_REFLECTION_MAX_CHARACTERS", &["16000"]),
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
            self_memory: env.boolean("SELF_MEMORY_ENABLED")?.unwrap_or(true),
            enabled: env
                .boolean("MEMORY_SELF_REFLECTION_ENABLED")?
                .unwrap_or(true),
            timeout: env
                .number(
                    "MEMORY_SELF_REFLECTION_TIMEOUT_SECONDS",
                    "above 0 and at most 86400",
                    |seconds| seconds > 0.0 && seconds <= 86400.0,
                )?
                .map(Duration::from_secs_f64),
            max_output: env.integer(
                "MEMORY_SELF_REFLECTION_MAX_OUTPUT_TOKENS",
                1..=i64::from(u32::MAX),
            )?,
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
