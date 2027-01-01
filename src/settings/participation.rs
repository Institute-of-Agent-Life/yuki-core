//! The semantic observer that decides when to join a group's talk. Here a plugin observes and
//! proposes; it has its own model, key and state, which its [plugins.*] section names.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config};
use std::path::Path;

pub(crate) struct Settings {
    /// Whether a participation plugin may put anything before Main. Off where nobody says, as upstream's is; a Host
    /// that had one before goes on (`stored::kept`).
    pub(crate) admits: bool,
    asked: bool,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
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
    fn read(env: &Env) -> Result<Self> {
        let set = env.boolean("CONVERSATION_SEMANTIC_PARTICIPATION_ENABLED")?;
        Ok(Self {
            admits: set.unwrap_or(false),
            asked: set == Some(true),
        })
    }
    fn notices(&self, config: &Config, _data: &Path) -> Vec<String> {
        let idle = self.asked && !config.plugins.iter().any(|p| p.participation.is_some());
        idle.then(|| {
            "CONVERSATION_SEMANTIC_PARTICIPATION_ENABLED has no effect without a participation plugin"
                .to_owned()
        })
        .into_iter()
        .collect()
    }
}
