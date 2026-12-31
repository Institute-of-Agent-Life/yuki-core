//! Installed plugins and the limits they run under.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("PLUGIN_SYSTEM_ENABLED", &["false"]),
        Unsupported("PLUGIN_DIRECTORY", &["plugins"]),
        Unsupported("PLUGIN_DIRECT_COMMAND_BINDINGS", &["{}"]),
        Unsupported("PLUGIN_HOOK_TIMEOUT_SECONDS", &["3"]),
        Unsupported("PLUGIN_START_TIMEOUT_SECONDS", &["10"]),
        Unsupported("PLUGIN_STOP_TIMEOUT_SECONDS", &["10"]),
        Unsupported("PLUGIN_BACKGROUND_TASK_LIMIT", &["4"]),
        Unsupported("PLUGIN_FAILURE_DISABLE_THRESHOLD", &["3"]),
        Unsupported("PLUGIN_HTTP_MAX_RESPONSE_BYTES", &["2097152"]),
        Unsupported("PLUGIN_HTTP_TIMEOUT_SECONDS", &["15"]),
        Unsupported("PLUGIN_AI_SESSION_MAX_HISTORY_MESSAGES", &["200"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
