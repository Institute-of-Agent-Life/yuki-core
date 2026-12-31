//! The files and directories a deployment keeps outside the data directory.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported(
            "MODEL_PROFILES_FILE",
            &[
                "webui-config/model_profiles.toml",
                "/app/webui-config/model_profiles.toml",
            ],
        ),
        Unsupported("CONTROL_OPERATORS_FILE", &[]),
        Unsupported(
            "SOUL_FILE",
            &["character/SOUL.md", "/app/character/SOUL.md"],
        ),
        Unsupported(
            "PLATFORMS_FILE",
            &[
                "webui-config/platforms.toml",
                "/app/webui-config/platforms.toml",
            ],
        ),
        Unsupported("SOCIAL_GATEWAY_TRANSFER_DIRECTORY", &["/yuki-transfer"]),
        Unsupported("SANDBOX_SOCKET", &["/run/yuki-sandbox/manager.sock"]),
        Unsupported("WORKSPACE_DIRECTORY", &["workspace", "/app/workspace"]),
        Unsupported(
            "CONVERSATION_MEDIA_CACHE_DIRECTORY",
            &[
                "data/conversation-media-cache",
                "/app/data/conversation-media-cache",
            ],
        ),
        Unsupported(
            "SOCIAL_TRANSFER_DIRECTORY",
            &["social-transfer", "/app/social-transfer"],
        ),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
