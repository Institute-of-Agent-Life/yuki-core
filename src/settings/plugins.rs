//! Installed plugins and the limits they run under.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config};
use std::path::Path;

pub(crate) struct Settings {
    enabled: Option<bool>,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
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
    fn read(env: &Env) -> Result<Self> {
        Ok(Self {
            enabled: env.boolean("PLUGIN_SYSTEM_ENABLED")?,
        })
    }
    /// Upstream's switch governs the plugins a person adds. What upstream has built in and this
    /// Host runs as an official plugin, the environment tools among them, is not one of those.
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        if self.enabled == Some(false) {
            let (kept, off) = std::mem::take(&mut config.plugins)
                .into_iter()
                .partition(|install| install.namespace.starts_with("official."));
            config.plugins = kept;
            config.plugins_off = off;
        }
        Ok(())
    }
    fn notices(&self, config: &Config, _data: &Path) -> Vec<String> {
        config
            .plugins_off
            .iter()
            .map(|install| format!("PLUGIN_SYSTEM_ENABLED turns plugin {} off", install.id))
            .collect()
    }
}
