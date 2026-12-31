//! The QQ gateway: its token, its groups, and how a reply is split.
use super::{Env, Family};
use crate::{
    Result, config::Config, gateway::qq::GroupPolicy, ingress::group_recovery::number,
    social::split::Limits,
};
use serde_json::json;
use std::{collections::HashMap, path::Path};

/// What upstream's .env.example holds in place of a token. Everybody can read it.
const PLACEHOLDER: &str = "replace-with-";

pub(crate) struct Settings {
    /// The key of the SnowLuma connection.
    pub(crate) token: Option<String>,
    /// How old a message missed while the gateway was away may be. Zero asks for none.
    pub(crate) catchup_seconds: i64,
    /// Whether messages of an enabled group that nobody addressed to the Bot are kept.
    pub(crate) observes: bool,
    groups: Vec<String>,
    message_chars: Option<usize>,
    reply_messages: Option<usize>,
}

impl Settings {
    /// Whether the token may bring in the Bot of a deployment that has not named one.
    pub(crate) fn adopts(&self) -> bool {
        self.token
            .as_deref()
            .is_some_and(|token| !token.starts_with(PLACEHOLDER))
    }
    /// ENABLED_GROUPS, each answering when it is addressed, as upstream creates them.
    pub(crate) fn groups(&self) -> HashMap<String, GroupPolicy> {
        self.groups
            .iter()
            .map(|group| (group.clone(), GroupPolicy::Mention))
            .collect()
    }
    pub(crate) fn reply(&self, file: Limits) -> Limits {
        Limits {
            max_qq_message_chars: self.message_chars.unwrap_or(file.max_qq_message_chars),
            hard_max_messages: self.reply_messages.unwrap_or(file.hard_max_messages),
        }
    }
}

impl Family for Settings {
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
            observes: env.boolean("OBSERVE_ENABLED_GROUPS")?.unwrap_or(true),
            groups: env
                .list("ENABLED_GROUPS")?
                .unwrap_or_default()
                .iter()
                .map(|group| {
                    number(&json!(group)).ok_or("ENABLED_GROUPS must list QQ group numbers")
                })
                .collect::<std::result::Result<_, _>>()?,
            message_chars: count("MAX_QQ_MESSAGE_CHARS")?,
            reply_messages: count("REPLY_HARD_MAX_MESSAGES")?,
        })
    }
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        if let Some(qq) = &mut config.qq {
            qq.reply = self.reply(qq.reply);
            // Upstream enables the groups it does not know yet. One with a policy keeps it.
            let known: Vec<_> = qq
                .groups
                .keys()
                .filter_map(|key| number(&json!(key)))
                .collect();
            for (group, policy) in self.groups() {
                if !known.contains(&group) {
                    qq.groups.insert(group, policy);
                }
            }
        }
        Ok(())
    }
    fn notices(&self, config: &Config, _data: &Path) -> Vec<String> {
        let idle = config.qq.is_none() && self.token.is_some() && !self.adopts();
        idle.then(|| "ONEBOT_ACCESS_TOKEN is still the example's text, so no Bot is adopted".into())
            .into_iter()
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use crate::settings::given;

    #[test]
    fn only_a_token_of_its_own_adopts_a_bot() {
        for (token, adopts) in [
            ("synthetic-token", true),
            ("", false),
            ("  ", false),
            ("replace-with-a-long-random-token", false),
        ] {
            let set = given(&[("ONEBOT_ACCESS_TOKEN", token)]).unwrap();
            assert_eq!(set.qq.adopts(), adopts);
        }
        assert!(!given(&[]).unwrap().qq.adopts());
    }

    #[test]
    fn groups_are_numbers_and_answer_when_addressed() {
        let set = given(&[("ENABLED_GROUPS", " 700, 0701,,700 ")]).unwrap();
        let mut groups: Vec<_> = set.qq.groups().into_keys().collect();
        groups.sort();
        assert_eq!(groups, ["700", "701"]);
        let error = given(&[("ENABLED_GROUPS", "700,private")]).err().unwrap();
        assert!(!error.to_string().contains("private"));
    }
}
