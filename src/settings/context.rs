//! What one turn may hold: the compaction trigger, the clock it reads, result pages.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("CONTEXT_COMPACT_TRIGGER_TOKENS", &["96000"]),
        Unsupported("DEFAULT_TIMEZONE", &["Asia/Shanghai"]),
        Unsupported("TOOLING_RESULT_TOKEN_BUDGET", &[]),
        Unsupported("VISION_MAX_FRAMES_PER_TURN", &["32"]),
        Unsupported("WEB_SEARCH_MAX_RESULTS", &["5"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
