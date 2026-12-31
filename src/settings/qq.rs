//! The QQ gateway: its token, its groups, and how a reply is split.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings {
    /// The key of the SnowLuma connection.
    pub(crate) token: Option<String>,
    /// How old a message missed while the gateway was away may be. Zero asks for none.
    pub(crate) catchup_seconds: i64,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("ENABLED_GROUPS", &[]),
        Unsupported("OBSERVE_ENABLED_GROUPS", &["true"]),
        Unsupported("MAX_QQ_MESSAGE_CHARS", &["1800"]),
        Unsupported("REPLY_HARD_MAX_MESSAGES", &["10"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        Ok(Self {
            token: env.text("ONEBOT_ACCESS_TOKEN")?,
            catchup_seconds: env
                .integer("ONEBOT_RECONNECT_CATCHUP_MAX_AGE_SECONDS", 0..=i64::MAX)?
                .unwrap_or(3600),
        })
    }
}
