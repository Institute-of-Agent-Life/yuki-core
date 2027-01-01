//! How conversations open, wait and wake. Unset, Yuki answers a person after `merge_ms` and an open
//! group once it has been quiet for three seconds, pauses between the parts of a reply, and wakes
//! only for what a person or a plugin starts.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config};
use std::{collections::HashSet, path::Path, time::Duration};

pub(crate) struct Settings {
    /// Bounds of the random pause between two parts of one reply, in seconds.
    pause: (f64, f64),
    /// Whether an open group answers what nobody addressed to the Bot.
    pub(crate) auto_reply: bool,
    autonomous: bool,
    proactive: bool,
    /// Seconds between two wakes of her own.
    interval: Option<f64>,
    /// Milliseconds an open group has to be quiet before an answer nobody asked for.
    pub(crate) quiet_ms: i64,
    /// Whether a new message ends a turn Yuki began herself.
    pub(crate) interrupts: bool,
    /// Messages on each side of the one read_chat reads around.
    pub(crate) around: Option<i64>,
    /// Messages on a page of read_chat.
    pub(crate) recent: Option<i64>,
    prefix: Option<String>,
    ignored: HashSet<String>,
}

/// Longer than any wait a deployment means, and safe to add to a clock.
const LONGEST: f64 = 1e9;

impl Settings {
    /// A pause drawn between the two bounds, whichever is larger.
    pub(crate) fn pause(&self) -> Result<Option<Duration>> {
        let (from, to) = self.pause;
        if from <= 0.0 && to <= 0.0 {
            return Ok(None);
        }
        let mut bytes = [0; 4];
        getrandom::fill(&mut bytes).map_err(|_| "reply pause unavailable")?;
        let share = f64::from(u32::from_ne_bytes(bytes)) / f64::from(u32::MAX);
        Ok(Some(Duration::from_secs_f64(
            (from + (to - from) * share).max(0.0),
        )))
    }
    /// Whether Yuki may begin a turn, and whether she may without anything a person said.
    pub(crate) fn begins(&self, sourced: bool) -> bool {
        self.autonomous && (sourced || self.proactive)
    }
    /// The slot of her own wake at this time. A slot passed while the Host was down is not made up.
    pub(crate) fn wake_slot(&self, now_ms: i64) -> Option<String> {
        let interval = self.interval.filter(|_| self.begins(false))?;
        let slot = (now_ms as f64 / 1000.0 / interval).floor();
        Some(format!("{interval}:{slot}"))
    }
    pub(crate) fn prefix(&self) -> Option<&str> {
        self.prefix.as_deref()
    }
    /// Whether this text starts with AI_PREFIX. What a mention of the Bot in front hides, its reader takes off first.
    pub(crate) fn calls(&self, text: &str) -> bool {
        let Some(prefix) = &self.prefix else {
            return false;
        };
        text.trim()
            .strip_prefix(prefix.as_str())
            .is_some_and(|rest| rest.is_empty() || rest.starts_with(' '))
    }
    /// Whether IGNORED_BOT_USERS names this account number.
    pub(crate) fn ignores(&self, native: &str) -> bool {
        self.ignored.contains(native)
    }
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        // One writer admits effects here: there is no gate to wait for.
        Unsupported("CONVERSATION_EFFECT_GATE_TIMEOUT_SECONDS", &["30"]),
        // Upstream declares it and reads it nowhere; tokens bound what a turn holds.
        Unsupported("LOCAL_CONTEXT_EVENT_LIMIT", &["2048"]),
        // No loop sweeps the store: what expires is judged when it is read.
        Unsupported("PROCESSED_EVENT_CLEANUP_SECONDS", &["3600"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        let seconds = |name| -> Result<Option<f64>> {
            Ok(env
                .number(name, "of at least 0", |number| number >= 0.0)?
                .map(|number| number.min(LONGEST)))
        };
        let from = seconds("DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS")?;
        let to = seconds("DAILY_CHAT_MESSAGE_DELAY_MAX_SECONDS")?;
        Ok(Self {
            pause: (from.unwrap_or(1.0), to.unwrap_or(2.0)),
            auto_reply: env
                .boolean("CONVERSATION_AUTO_REPLY_ENABLED")?
                .unwrap_or(true),
            autonomous: env
                .boolean("CONVERSATION_AUTONOMOUS_ENABLED")?
                .unwrap_or(true),
            proactive: env
                .boolean("CONVERSATION_PROACTIVE_WAKEUP_ENABLED")?
                .unwrap_or(true),
            interval: seconds("CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS")?
                .filter(|interval| *interval > 0.0),
            quiet_ms: (seconds("CONVERSATION_AUTONOMOUS_DEBOUNCE_SECONDS")?.unwrap_or(3.0) * 1000.0)
                as i64,
            interrupts: env
                .boolean("CONVERSATION_INTERRUPT_AUTONOMOUS_ON_NEW_MESSAGE")?
                .unwrap_or(true),
            around: env
                .integer("CONVERSATION_HISTORY_AROUND_CONTEXT", 0..=i64::MAX - 1)?
                .or(Some(6)),
            recent: env.integer("RECENT_HISTORY_TOOL_LIMIT", 1..=i64::MAX - 1)?,
            prefix: env.text("AI_PREFIX")?,
            ignored: env
                .list("IGNORED_BOT_USERS")?
                .unwrap_or_default()
                .iter()
                .map(|user| crate::identity::native("qq", user).to_owned())
                .collect(),
        })
    }
    fn notices(&self, config: &Config, _data: &Path) -> Vec<String> {
        let idle = self.interval.is_some() && (config.main.is_none() || !self.begins(false));
        idle.then(|| {
            "CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS has no effect while Main or her own turns are off"
                .to_owned()
        })
        .into_iter()
        .collect()
    }
}

#[cfg(test)]
mod tests {
    use crate::settings::given;

    #[test]
    fn a_pause_stays_between_its_bounds_in_either_order() {
        let unset = given(&[]).unwrap().conversation;
        assert_eq!(
            (unset.pause, unset.quiet_ms, unset.interrupts),
            ((1.0, 2.0), 3000, true)
        );
        let none = given(&[
            ("DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS", "0"),
            ("DAILY_CHAT_MESSAGE_DELAY_MAX_SECONDS", "0"),
            ("CONVERSATION_AUTONOMOUS_DEBOUNCE_SECONDS", "0"),
        ])
        .unwrap()
        .conversation;
        assert!(none.pause().unwrap().is_none() && none.quiet_ms == 0);
        for (min, max) in [("0.25", "0.5"), ("0.5", "0.25")] {
            let set = given(&[
                ("DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS", min),
                ("DAILY_CHAT_MESSAGE_DELAY_MAX_SECONDS", max),
            ])
            .unwrap();
            for _ in 0..32 {
                let pause = set.conversation.pause().unwrap().unwrap().as_secs_f64();
                assert!((0.249..=0.501).contains(&pause));
            }
        }
        let one = given(&[("DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS", "2")]).unwrap();
        let pause = one.conversation.pause().unwrap().unwrap().as_secs_f64();
        assert!((1.999..=2.001).contains(&pause));
    }

    #[test]
    fn an_open_group_is_quiet_for_three_seconds_unless_a_setting_says_so() {
        let quiet = |set: &[(&str, &str)]| given(set).unwrap().conversation.quiet_ms;
        assert_eq!(quiet(&[]), 3000);
        let name = "CONVERSATION_AUTONOMOUS_DEBOUNCE_SECONDS";
        assert_eq!(quiet(&[(name, "0")]), 0);
        assert_eq!(quiet(&[(name, "1.5")]), 1500);
    }

    #[test]
    fn a_prefix_calls_only_at_the_start_and_as_a_word() {
        let set = given(&[("AI_PREFIX", "!ai")]).unwrap().conversation;
        for text in ["!ai", " !ai hello"] {
            assert!(set.calls(text));
        }
        // Upstream: `stripped == ai_prefix or stripped.startswith(f"{ai_prefix} ")`. A mention in front is taken
        // off before, and only a native one: words that look like it hide the prefix.
        for text in [
            "!aim",
            "hello !ai",
            "!AI hello",
            "",
            "[提及Agent] !ai hello",
        ] {
            assert!(!set.calls(text));
        }
        assert!(!given(&[]).unwrap().conversation.calls("!ai hello"));
    }

    #[test]
    fn an_ignored_account_is_its_number_however_it_was_written() {
        let set = given(&[("IGNORED_BOT_USERS", "00200, 300")]).unwrap();
        for user in ["200", "300"] {
            assert!(set.conversation.ignores(user));
        }
        assert!(!set.conversation.ignores("20"));
    }

    #[test]
    fn a_wake_slot_changes_with_the_interval_and_needs_both_switches() {
        let interval = ("CONVERSATION_SELF_WAKEUP_INTERVAL_SECONDS", "60");
        let set = given(&[interval]).unwrap().conversation;
        assert_eq!(set.wake_slot(119_999).as_deref(), Some("60:1"));
        assert_eq!(set.wake_slot(120_000).as_deref(), Some("60:2"));
        for switch in [
            "CONVERSATION_AUTONOMOUS_ENABLED",
            "CONVERSATION_PROACTIVE_WAKEUP_ENABLED",
        ] {
            let off = given(&[interval, (switch, "false")]).unwrap().conversation;
            assert!(off.wake_slot(120_000).is_none());
        }
        let zero = given(&[(interval.0, "0")]).unwrap().conversation;
        assert!(zero.wake_slot(120_000).is_none());
        assert!(given(&[]).unwrap().conversation.wake_slot(0).is_none());
    }

    #[test]
    fn a_proposal_without_a_source_needs_the_proactive_switch() {
        let quiet = given(&[("CONVERSATION_PROACTIVE_WAKEUP_ENABLED", "false")]).unwrap();
        assert!(quiet.conversation.begins(true) && !quiet.conversation.begins(false));
        let off = given(&[("CONVERSATION_AUTONOMOUS_ENABLED", "false")]).unwrap();
        assert!(!off.conversation.begins(true) && !off.conversation.begins(false));
    }
}
