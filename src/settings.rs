//! Upstream's environment variables, read once when a command starts.
//!
//! One rule decides between a variable and `yuki.toml`: a variable that is set replaces the
//! file's value, and one that is not set leaves the file, and then the Host's default, alone.
//! A deployment that sets none of them runs exactly as its `yuki.toml` says. Names are
//! upstream's and not case-sensitive. A value that is out of bounds refuses the start and is
//! never repeated: an error or a notice names the variable only.
//!
//! A value an administrator stored in chat stands in for the variable; `stored` has those rules.
//!
//! Each file below owns one family: its struct, its bounds, what it changes in the
//! configuration, and `WITHOUT_EFFECT`, upstream's variables of that family which change
//! nothing here yet. To make one work, take it off that list and read it in the same file.
pub(crate) mod app;
pub(crate) mod audio;
pub(crate) mod automation;
pub(crate) mod context;
pub(crate) mod conversation;
pub(crate) mod directories;
pub(crate) mod dream;
pub(crate) mod embedding;
mod env;
pub(crate) mod limits;
pub(crate) mod logging;
pub(crate) mod participation;
pub(crate) mod plugins;
pub(crate) mod qq;
pub(crate) mod reflection;
pub(crate) mod retrieval;
pub(crate) mod stored;
pub(crate) mod tooling;
pub(crate) mod vision;
pub(crate) mod web;
pub(crate) mod work;

use crate::{Result, config::Config};
use env::Env;
use std::{path::Path, sync::LazyLock};

/// An upstream variable that changes nothing here, and the values a deployment may give it
/// without expecting a change: upstream's default, and what upstream's Compose file sets.
struct Unsupported(&'static str, &'static [&'static str]);

trait Family: Sized {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[];
    fn read(env: &Env) -> Result<Self>;
    /// Replace what the file says with what is set.
    fn apply(&self, _config: &mut Config, _data: &Path) -> Result<()> {
        Ok(())
    }
    /// What is set and cannot take effect in this deployment, one sentence each.
    fn notices(&self, _config: &Config, _data: &Path) -> Vec<String> {
        Vec::new()
    }
}

macro_rules! families {
    ($($name:ident),* $(,)?) => {
        pub(crate) struct Settings {
            $(pub(crate) $name: $name::Settings,)*
            without_effect: Vec<&'static str>,
        }
        impl Settings {
            fn read(env: &Env) -> Result<Self> {
                let mut without_effect = Vec::new();
                $(for item in <$name::Settings as Family>::WITHOUT_EFFECT {
                    if env.differs(item.0, item.1) {
                        without_effect.push(item.0);
                    }
                })*
                Ok(Self {
                    $($name: <$name::Settings as Family>::read(env)?,)*
                    without_effect,
                })
            }
            pub(crate) fn apply(&self, config: &mut Config, data: &Path) -> Result<()> {
                $(self.$name.apply(config, data)?;)*
                plugins::upkeep(config);
                Ok(())
            }
            pub(crate) fn notices(&self, config: &Config, data: &Path) -> Vec<String> {
                let mut notices: Vec<String> = self
                    .without_effect
                    .iter()
                    .map(|name| format!("{name} is set but this Host does not support it yet"))
                    .collect();
                $(notices.extend(self.$name.notices(config, data));)*
                notices
            }
        }
    };
}
// `directories` comes first: it may add the [main] section the others then change. So may `web` the
// [search] section, before `context`.
families!(
    directories,
    app,
    audio,
    automation,
    web,
    context,
    conversation,
    dream,
    embedding,
    limits,
    logging,
    participation,
    plugins,
    qq,
    reflection,
    retrieval,
    tooling,
    vision,
    work,
);

static UNSET: LazyLock<Settings> =
    LazyLock::new(|| Settings::read(&unset()).expect("no variable is set"));

#[cfg(not(test))]
fn unset() -> Env {
    Env::default()
}

/// What tests/harness/unpaced.py sets for every scene: upstream's defaults pace people, not tests.
#[cfg(test)]
fn unset() -> Env {
    let unpaced = [
        ("DAILY_CHAT_MESSAGE_DELAY_MIN_SECONDS", "0"),
        ("DAILY_CHAT_MESSAGE_DELAY_MAX_SECONDS", "0"),
        ("CONVERSATION_AUTONOMOUS_DEBOUNCE_SECONDS", "0"),
        ("CONVERSATION_INTERRUPT_AUTONOMOUS_ON_NEW_MESSAGE", "false"),
        ("GLOBAL_LLM_CONCURRENCY", "1024"),
        ("PER_USER_REQUESTS_PER_MINUTE", "1000000"),
        ("PER_GROUP_REQUESTS_PER_MINUTE", "1000000"),
        ("SUBAGENT_CONCURRENCY", "1024"),
        ("AUTOMATION_POLL_SECONDS", "0.01"),
        ("MEMORY_EMBEDDING_WORKER_INTERVAL_SECONDS", "0.3"),
        ("MEMORY_EMBEDDING_HTTP_CONCURRENCY", "1024"),
        ("ASR_TIMEOUT_SECONDS", "8"),
        ("MAX_INPUT_CHARACTERS", "1000000"),
        ("MAX_OUTPUT_CHARACTERS", "1000000"),
        ("PLUGIN_SYSTEM_ENABLED", "true"),
        ("CONVERSATION_SEMANTIC_PARTICIPATION_ENABLED", "true"),
    ];
    Env::new(
        unpaced
            .into_iter()
            .map(|(name, value)| (name.into(), value.into())),
    )
}

/// Read the process environment. Only the first call does; later ones see the same settings.
pub(crate) fn load() -> Result<&'static Settings> {
    stored::load(Env::from_process)?;
    Ok(get())
}

/// The settings that apply to the turn this is asked in, or to the whole deployment outside one.
/// None at all are set in a command that does not load them.
pub(crate) fn get() -> &'static Settings {
    stored::current().unwrap_or_else(|| LazyLock::force(&UNSET))
}

/// Settings as a deployment with exactly these variables reads them.
#[cfg(test)]
pub(crate) fn given(variables: &[(&str, &str)]) -> Result<Settings> {
    Settings::read(&Env::new(
        variables
            .iter()
            .map(|(name, value)| ((*name).into(), (*value).into())),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_error_and_a_notice_name_the_variable_and_never_its_value() {
        for (name, value) in [
            ("ONEBOT_RECONNECT_CATCHUP_MAX_AGE_SECONDS", "private-7"),
            ("WATCHDOG_CHECK_INTERVAL_SECONDS", "private-8"),
        ] {
            let error = given(&[(name, value)]).err().unwrap().to_string();
            assert!(error.contains(name) && !error.contains("private"));
        }
        let settings = given(&[("vision_timeout_seconds", "918273")]).unwrap();
        assert_eq!(settings.without_effect, ["VISION_TIMEOUT_SECONDS"]);
    }

    #[test]
    fn upstreams_default_in_any_spelling_is_no_change() {
        for value in ["120", "120.0", " 120 ", ""] {
            let settings = given(&[("VISION_TIMEOUT_SECONDS", value)]).unwrap();
            assert!(settings.without_effect.is_empty());
        }
    }
}
