//! Tool calls, their stored results, and subagents.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("AGENT_TOOL_RESULT_MAX_CHARACTERS", &["64000"]),
        Unsupported("TOOLING_MAX_PARALLEL_CALLS", &["8"]),
        Unsupported("TOOLING_RESULT_ITEM_LIMIT", &[]),
        Unsupported("TOOLING_RESULT_ARTIFACT_ENABLED", &["true"]),
        Unsupported("TOOLING_RESULT_ARTIFACT_RETENTION_SECONDS", &["86400"]),
        Unsupported("COMPUTER_SCREENSHOT_MAX_DIMENSION", &["1568"]),
        Unsupported("COMPUTER_SCREENSHOT_MAX_PIXELS", &["1150000"]),
        Unsupported("RUNTIME_WORK_ENABLED", &["true"]),
        Unsupported("SUBAGENTS_ENABLED", &["true"]),
        Unsupported("SUBAGENT_CONCURRENCY", &["2"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
