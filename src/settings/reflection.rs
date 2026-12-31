//! The self-reflection of the memory plugin.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("MEMORY_SELF_REFLECTION_MAX_DAILY_CALLS", &["96"]),
        Unsupported("MEMORY_SELF_REFLECTION_TIMEZONE", &["Asia/Shanghai"]),
        Unsupported("MEMORY_SELF_REFLECTION_QUIET_SECONDS", &["300"]),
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
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
