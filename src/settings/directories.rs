//! The files and directories a deployment keeps outside the data directory. A relative path
//! starts at the working directory, as upstream's do; paths in `yuki.toml` start elsewhere.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config};
use std::{
    ffi::OsString,
    path::{Path, PathBuf},
};

const SOUL: &str = "SOUL.md";
const PLATFORMS: &str = "platforms.toml";

pub(crate) struct Settings {
    models: Option<PathBuf>,
    operators: Option<PathBuf>,
    soul: Option<PathBuf>,
    platforms: Option<PathBuf>,
    pub(crate) workspace: Option<PathBuf>,
    transfer: Option<PathBuf>,
    gateway_transfer: Option<String>,
    /// The environment Manager's socket, for the device routes and the environment plugin.
    pub(crate) sandbox_socket: Option<PathBuf>,
}

/// What a deployment runs its models with when its `yuki.toml` was written before it had a model
/// file. The file replaces the protocol, address, model and output limit at every start.
const BASELINE: &str = r#"
endpoint = "http://127.0.0.1:9/v1/chat/completions"
model = "model-profiles"
name = "Yuki"
timezone = "Asia/Shanghai"
merge_ms = 450
root_slots = 64
max_input_units = 4000000
max_output = 32768
allow_remote = true
"#;

impl Settings {
    pub(crate) fn soul_file(&self, data: &Path) -> PathBuf {
        self.soul.clone().unwrap_or_else(|| data.join(SOUL))
    }
    /// Where the platform settings and their secrets are. A pair already kept in the data
    /// directory stays in use until the named directory has one.
    pub(crate) fn platforms_directory(&self, data: &Path) -> PathBuf {
        match self.platforms.as_ref().and_then(|file| file.parent()) {
            Some(directory) if !self.platforms_in_data(data) => directory.to_owned(),
            _ => data.to_owned(),
        }
    }
    fn platforms_in_data(&self, data: &Path) -> bool {
        self.platforms.as_ref().is_some_and(|file| !file.exists()) && data.join(PLATFORMS).exists()
    }
    /// A variable the Host fills in for a plugin that asks for it and was not given it.
    pub(crate) fn plugin_variable(&self, name: &str) -> Option<OsString> {
        (name == "YUKI_ENV_MANAGER_SOCKET")
            .then(|| self.sandbox_socket.clone())
            .flatten()
            .map(PathBuf::into_os_string)
    }
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        // Received media are kept in the database, so there is no directory to move.
        Unsupported(
            "CONVERSATION_MEDIA_CACHE_DIRECTORY",
            &[
                "data/conversation-media-cache",
                "/app/data/conversation-media-cache",
            ],
        ),
    ];
    fn read(env: &Env) -> Result<Self> {
        let path = |name: &str| -> Result<Option<PathBuf>> {
            Ok(env.text(name)?.map(std::path::absolute).transpose()?)
        };
        // Both are replaced by renaming a file beside them, under the one name the Host knows.
        let named = |name: &str, file: &str| -> Result<Option<PathBuf>> {
            let path = path(name)?;
            if path
                .as_ref()
                .is_some_and(|path| path.file_name() != Some(file.as_ref()))
            {
                return Err(crate::refused(format!(
                    "{name} must name a file called {file}"
                )));
            }
            Ok(path)
        };
        Ok(Self {
            models: path("MODEL_PROFILES_FILE")?,
            operators: path("CONTROL_OPERATORS_FILE")?,
            soul: named("SOUL_FILE", SOUL)?,
            platforms: named("PLATFORMS_FILE", PLATFORMS)?,
            workspace: path("WORKSPACE_DIRECTORY")?,
            transfer: path("SOCIAL_TRANSFER_DIRECTORY")?,
            gateway_transfer: env.text("SOCIAL_GATEWAY_TRANSFER_DIRECTORY")?,
            sandbox_socket: path("SANDBOX_SOCKET")?,
        })
    }
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        if let Some(models) = self.models.as_ref().filter(|file| file.exists()) {
            config.model_profiles_file = Some(models.clone());
            if config.main.is_none() {
                let profile = |task: &str| -> Result<crate::runtime::main::Config> {
                    let mut profile: crate::runtime::main::Config = toml::from_str(BASELINE)?;
                    profile.profile_task = Some(task.into());
                    Ok(profile)
                };
                config.main = Some(profile("chat_agent")?);
                if config.extraction.is_none() {
                    config.extraction = Some(crate::memory::extract::Config::new(profile(
                        "memory_extraction",
                    )?));
                }
            }
        }
        if self.operators.is_some() {
            config.operator_registry_file.clone_from(&self.operators);
        }
        if self.workspace.is_some() {
            config.media.input_root.clone_from(&self.workspace);
        }
        if self.transfer.is_some() {
            config.media.transfer_directory.clone_from(&self.transfer);
        }
        if self.gateway_transfer.is_some() {
            config
                .media
                .gateway_transfer_directory
                .clone_from(&self.gateway_transfer);
        }
        Ok(())
    }
    fn notices(&self, _config: &Config, data: &Path) -> Vec<String> {
        let mut notices = Vec::new();
        if self.models.as_ref().is_some_and(|file| !file.exists()) {
            notices.push("MODEL_PROFILES_FILE names no file yet, so it is not used".into());
        }
        if self.platforms_in_data(data) {
            notices.push(
                "PLATFORMS_FILE names no file yet; platforms.toml in the data directory is used"
                    .into(),
            );
        }
        notices
    }
}

#[cfg(test)]
mod tests {
    use crate::settings::given;

    #[test]
    fn the_soul_and_platform_files_keep_their_names() {
        for name in ["SOUL_FILE", "PLATFORMS_FILE"] {
            let error = given(&[(name, "/srv/private.txt")]).err().unwrap();
            assert!(error.to_string().contains(name) && !error.to_string().contains("private"));
        }
        let data = std::path::Path::new("/srv/data");
        let set = given(&[("SOUL_FILE", "/srv/character/SOUL.md")]).unwrap();
        assert_eq!(
            set.directories.soul_file(data),
            std::path::Path::new("/srv/character/SOUL.md")
        );
        assert_eq!(
            given(&[]).unwrap().directories.soul_file(data),
            data.join("SOUL.md")
        );
    }

    #[test]
    fn the_baseline_is_a_valid_profile() {
        let profile: crate::runtime::main::Config = toml::from_str(super::BASELINE).unwrap();
        profile.validate().unwrap();
        crate::memory::extract::Config::new(profile)
            .validate()
            .unwrap();
    }
}
