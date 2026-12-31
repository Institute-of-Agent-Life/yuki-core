//! The semantic observer that decides when to join a group's talk.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("CONVERSATION_SEMANTIC_PARTICIPATION_ENABLED", &["false"]),
        Unsupported("SEMANTIC_PARTICIPATION_API_KEY", &[]),
        Unsupported("SEMANTIC_PARTICIPATION_MODEL", &["jev-1.13.0"]),
        Unsupported(
            "SEMANTIC_PARTICIPATION_STATE_PATH",
            &["data/participation.sqlite3"],
        ),
        Unsupported(
            "SEMANTIC_PARTICIPATION_MODEL_CONFIG_FILE",
            &["config/autonomous-model.json"],
        ),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
