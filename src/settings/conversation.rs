//! How conversations open, wait and wake.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS", &["1"]),
        Unsupported("DAILY_CHAT_MESSAGE_DELAY_MAX_SECONDS", &["2"]),
        Unsupported("CONVERSATION_AUTO_REPLY_ENABLED", &["true"]),
        Unsupported("CONVERSATION_PROACTIVE_WAKEUP_ENABLED", &["true"]),
        Unsupported("CONVERSATION_AUTONOMOUS_ENABLED", &["true"]),
        Unsupported("CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS", &["0"]),
        Unsupported("CONVERSATION_AUTONOMOUS_DEBOUNCE_SECONDS", &["3"]),
        Unsupported(
            "CONVERSATION_INTERRUPT_AUTONOMOUS_ON_NEW_MESSAGE",
            &["true"],
        ),
        Unsupported("CONVERSATION_EFFECT_GATE_TIMEOUT_SECONDS", &["30"]),
        Unsupported("CONVERSATION_HISTORY_AROUND_CONTEXT", &["6"]),
        Unsupported("AI_PREFIX", &["!ai"]),
        Unsupported("IGNORED_BOT_USERS", &[]),
        Unsupported("RECENT_HISTORY_TOOL_LIMIT", &["20"]),
        Unsupported("LOCAL_CONTEXT_EVENT_LIMIT", &["2048"]),
        Unsupported("PROCESSED_EVENT_CLEANUP_SECONDS", &["3600"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
