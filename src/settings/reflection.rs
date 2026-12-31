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
    /// For one reflection request.
    pub(crate) timeout: Option<Duration>,
    pub(crate) max_output: Option<i64>,
    /// The hours of the day a cycle starts at.
    pub(crate) hours: Vec<u32>,
    /// How many batches one cycle reads.
    pub(crate) batches: usize,
    /// A conversation is due with this many unread messages, or characters in them, or seconds since the oldest.
    pub(crate) event_threshold: i64,
    pub(crate) character_threshold: i64,
    pub(crate) max_wait: f64,
    /// What one batch holds.
    pub(crate) max_events: usize,
    pub(crate) max_characters: usize,
}

impl Settings {
    pub(crate) fn zone(&self) -> &str {
        self.timezone.as_deref().unwrap_or("Asia/Shanghai")
    }
}

fn hours(env: &Env) -> Result<Vec<u32>> {
    const NAME: &str = "MEMORY_SELF_REFLECTION_SCHEDULE_HOURS";
    let Some(items) = env.list(NAME)? else {
        return Ok(vec![4, 12, 20]);
    };
    let hours: Option<Vec<u32>> = items
        .iter()
        .map(|item| item.parse().ok().filter(|hour| *hour < 24))
        .collect();
    hours
        .filter(|hours| !hours.is_empty())
        .ok_or_else(|| crate::refused(format!("{NAME} must be hours from 0 to 23")))
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("MEMORY_SELF_REFLECTION_TOOL_RECEIPT_CHARACTERS", &["2000"]),
        Unsupported("MEMORY_SELF_REFLECTION_TOOL_RECEIPT_RETENTION_DAYS", &["7"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        let most = i64::from(u32::MAX);
        let count = |name: &str, unset: i64| -> Result<i64> {
            Ok(env.integer(name, 1..=most)?.unwrap_or(unset))
        };
        // The plugin reads this one itself; a wrong value is refused here.
        env.number(
            "MEMORY_SELF_REFLECTION_POLL_SECONDS",
            "above 0 and at most 86400",
            |seconds| seconds > 0.0 && seconds <= 86400.0,
        )?;
        Ok(Self {
            hours: hours(env)?,
            batches: usize::try_from(count(
                "MEMORY_SELF_REFLECTION_MAX_BATCHES_PER_RUN",
                count("MEMORY_SELF_REFLECTION_MAX_SESSIONS_PER_RUN", 32)?,
            )?)?,
            event_threshold: count("MEMORY_SELF_REFLECTION_EVENT_THRESHOLD", 50)?,
            character_threshold: count("MEMORY_SELF_REFLECTION_CHARACTER_THRESHOLD", 8000)?,
            max_wait: env
                .number(
                    "MEMORY_SELF_REFLECTION_MAX_WAIT_SECONDS",
                    "above 0 and at most 31536000",
                    |seconds| seconds > 0.0 && seconds <= 31_536_000.0,
                )?
                .unwrap_or(28_800.0),
            max_events: usize::try_from(count("MEMORY_SELF_REFLECTION_MAX_EVENTS", 200)?)?,
            max_characters: usize::try_from(count(
                "MEMORY_SELF_REFLECTION_MAX_CHARACTERS",
                16_000,
            )?)?,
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
                .map(Duration::from_secs_f64)
                .or(Some(Duration::from_secs(180))),
            max_output: env
                .integer(
                    "MEMORY_SELF_REFLECTION_MAX_OUTPUT_TOKENS",
                    1..=i64::from(u32::MAX),
                )?
                .or(Some(32768)),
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
