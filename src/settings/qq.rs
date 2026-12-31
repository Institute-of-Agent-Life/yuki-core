//! The QQ gateway: its token, its groups, and how a reply is split.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config, social::split::Limits};
use std::path::Path;

pub(crate) struct Settings {
    /// The key of the SnowLuma connection.
    pub(crate) token: Option<String>,
    /// How old a message missed while the gateway was away may be. Zero asks for none.
    pub(crate) catchup_seconds: i64,
    message_chars: Option<usize>,
    reply_messages: Option<usize>,
}

impl Settings {
    fn reply(&self, file: Limits) -> Limits {
        Limits {
            max_qq_message_chars: self.message_chars.unwrap_or(file.max_qq_message_chars),
            hard_max_messages: self.reply_messages.unwrap_or(file.hard_max_messages),
        }
    }
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("ENABLED_GROUPS", &[]),
        Unsupported("OBSERVE_ENABLED_GROUPS", &["true"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        let count = |name| -> Result<Option<usize>> {
            Ok(env
                .integer(name, 1..=i64::MAX)?
                .map(usize::try_from)
                .transpose()?)
        };
        Ok(Self {
            token: env.text("ONEBOT_ACCESS_TOKEN")?,
            catchup_seconds: env
                .integer("ONEBOT_RECONNECT_CATCHUP_MAX_AGE_SECONDS", 0..=i64::MAX)?
                .unwrap_or(3600),
            message_chars: count("MAX_QQ_MESSAGE_CHARS")?,
            reply_messages: count("REPLY_HARD_MAX_MESSAGES")?,
        })
    }
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        if let Some(qq) = &mut config.qq {
            qq.reply = self.reply(qq.reply);
        }
        Ok(())
    }
}
