//! Installed plugins and the limits they run under.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config, host::Install};
use std::path::{Path, PathBuf};

/// What the namespace of every plugin this project ships begins with.
const OFFICIAL: &str = "official.";
/// Not upstream's: the image says here which plugins it carries.
const BUNDLED: &str = "YUKI_BUNDLED_PLUGINS";

pub(crate) struct Settings {
    /// Off where nobody says, as upstream's is; a Host that ran plugins before goes on (`stored::kept`).
    enabled: Option<bool>,
    bundled: Option<PathBuf>,
}

/// The plugins an image carries, declared as `yuki.toml` declares one.
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Bundle {
    plugins: Vec<Install>,
}

/// Add the image's plugins. A plugin `yuki.toml` declares under the same id or namespace, or with
/// the same tool or command, stands in for the image's. Grants, digests and approval are those of
/// any other installation.
fn bundle(text: &str, plugins: &mut Vec<Install>) -> Result<()> {
    let bundle: Bundle = toml::from_str(text).map_err(|_| {
        crate::refused(format!("{BUNDLED} must name a file of plugin declarations"))
    })?;
    for install in bundle.plugins {
        if !install.namespace.starts_with(OFFICIAL) {
            return Err(crate::refused(format!(
                "{BUNDLED} may only declare official plugins"
            )));
        }
        let replaced = plugins.iter().any(|own| {
            own.id == install.id
                || own.namespace == install.namespace
                || !own.commands.is_disjoint(&install.commands)
                || own
                    .tools
                    .iter()
                    .any(|tool| install.tools.iter().any(|other| other.name == tool.name))
        });
        if !replaced {
            plugins.push(Install {
                bundled: true,
                ..install
            });
        }
    }
    Ok(())
}

/// Give an installation that keeps the memory by itself the main model's routes, and reflection's daily limit and its
/// wait for people. Without a main model there is no route, and the plugin waits for one.
pub(super) fn upkeep(config: &mut Config) {
    let files = config.model_profiles_file.is_some();
    let mut found = false;
    for install in &mut config.plugins {
        if !install.maintenance.as_ref().is_some_and(|p| p.automatic) {
            continue;
        }
        found = true;
        if let Some(main) = &config.main {
            for (name, route) in crate::host::maintenance::upkeep_routes(main, files) {
                install.aux_routes.entry(name).or_insert(route);
            }
        }
    }
    if found {
        config
            .reflection_budget
            .get_or_insert_default()
            .yield_to_people();
    }
}

impl Settings {
    /// Whether the plugins a person added run.
    pub(crate) fn on(&self) -> bool {
        self.enabled == Some(true)
    }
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
            bundled: env.text(BUNDLED)?.map(PathBuf::from),
        })
    }
    /// Upstream's switch governs the plugins a person adds. What upstream has built in and this
    /// Host runs as an official plugin, the environment tools among them, is not one of those.
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        if !self.on() {
            let (kept, off): (Vec<_>, Vec<_>) = std::mem::take(&mut config.plugins)
                .into_iter()
                .partition(|install| install.namespace.starts_with(OFFICIAL));
            config.plugins = kept;
            config.plugins_off = off;
        }
        if let Some(file) = &self.bundled {
            let text = std::fs::read_to_string(file).map_err(|_| {
                crate::refused(format!("{BUNDLED} names a file that cannot be read"))
            })?;
            bundle(&text, &mut config.plugins)?;
        }
        Ok(())
    }
    fn notices(&self, config: &Config, _data: &Path) -> Vec<String> {
        config
            .plugins_off
            .iter()
            .map(|install| match self.enabled {
                Some(_) => format!("PLUGIN_SYSTEM_ENABLED turns plugin {} off", install.id),
                None => format!(
                    "PLUGIN_SYSTEM_ENABLED is not set, so plugin {} is off",
                    install.id
                ),
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn declared(id: &str, namespace: &str, tool: &str) -> String {
        format!(
            "[[plugins]]\nid='{id}'\nnamespace='{namespace}'\nprogram='/usr/local/bin/yuki-env'\n\
             grants=['tool.call']\n[[plugins.tools]]\nname='{tool}'\ndescription='Status'\n\
             parallel_read=false\ncacheable=false\nschema={{type='object'}}\n"
        )
    }

    #[test]
    fn a_declaration_of_the_deployment_stands_in_for_the_images() {
        let image = declared("env", "official.env", "environment_status");
        for (id, namespace, tool) in [
            ("env", "own", "own_tool"),
            ("own", "official.env", "own_tool"),
            ("own", "own", "environment_status"),
        ] {
            let mut plugins = toml::from_str::<Bundle>(&declared(id, namespace, tool))
                .unwrap()
                .plugins;
            bundle(&image, &mut plugins).unwrap();
            assert_eq!(plugins.len(), 1);
            assert_eq!(plugins[0].id, id);
        }
        let mut plugins = Vec::new();
        bundle(&image, &mut plugins).unwrap();
        assert_eq!(plugins[0].id, "env");
    }

    #[test]
    fn only_official_plugins_come_with_an_image() {
        let mut plugins = Vec::new();
        assert!(bundle(&declared("env", "someone.env", "status"), &mut plugins).is_err());
        assert!(bundle("private = 1", &mut plugins).is_err());
        assert!(plugins.is_empty());
    }
}
