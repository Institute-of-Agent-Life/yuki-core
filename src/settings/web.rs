//! Searching the web. Reading a page is a plugin's, with its own resolver and retries.
use super::{Env, Family, Unsupported};
use crate::{
    Result,
    config::Config,
    model::search::{self, FROM_MODELS, Mode, Strategy},
};
use std::{path::Path, time::Duration};

/// The bounds of a search that goes to the Agent's own model. Its address, model and key come from the model file at
/// every start, so this address is one that nothing answers.
const BASELINE: &str = r#"
protocol = "openai_responses"
endpoint = "http://127.0.0.1:9/v1/responses"
model = "model-profiles"
name = "Search"
merge_ms = 0
root_slots = 64
max_input_units = 4000000
max_output = 32768
allow_remote = true
native_web_search = true
"#;

pub(crate) struct Settings {
    /// WEB_MODE, or the older WEB_ENABLED: whether the web is searched. None where neither is set.
    searches: Option<bool>,
    /// How long one search request may take.
    pub(crate) timeout: Duration,
    asked: bool,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported(
            "WEB_SEARCH_BRIDGE_STATE_PATH",
            &["data/web-search-bridge.sqlite3"],
        ),
        Unsupported("WEB_DOH_URL", &[]),
        // What a search returned stays with the call that asked for it.
        Unsupported("WEB_SOURCE_RETENTION_DAYS", &["7"]),
        // The last three belong to the retired Tavily search.
        Unsupported("WEB_SEARCH_DEPTH", &["advanced"]),
        Unsupported("WEB_MAX_RETRIES", &["1"]),
        Unsupported("WEB_GLOBAL_CONCURRENCY", &["4"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        let searches = match env.text("WEB_MODE")? {
            Some(mode) => Some(match mode.to_ascii_lowercase().as_str() {
                "native" | "both" => true,
                // Tavily is retired.
                "disabled" | "tavily" => false,
                _ => return Err(crate::refused("WEB_MODE must be disabled or native")),
            }),
            None => env.boolean("WEB_ENABLED")?,
        };
        let seconds = env.number("WEB_TIMEOUT_SECONDS", "above 0", |number| number > 0.0)?;
        Ok(Self {
            // An hour is longer than any search; the bound keeps the value a valid time.
            timeout: Duration::from_secs_f64(seconds.unwrap_or(30.0).min(3600.0)),
            asked: seconds.is_some_and(|seconds| seconds != 180.0),
            searches,
        })
    }
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        let Some(searches) = self.searches else {
            return Ok(());
        };
        if let Some(own) = &mut config.search {
            // The section names a connection of its own, which only the switch takes away.
            if !searches {
                own.mode = Mode::Disabled;
            }
        } else if searches && config.model_profiles_file.is_some() {
            config.search = Some(search::Config {
                mode: Mode::Native,
                // Which of them a profile uses is its search_mode.
                strategy: Strategy::Both,
                connection: Some(toml::from_str(BASELINE)?),
                connection_id: Some(FROM_MODELS.into()),
                credential_namespace: Some(FROM_MODELS.into()),
                cache_seconds: 600,
                max_results: search::DEFAULT_COUNT,
            });
        }
        Ok(())
    }
    fn notices(&self, config: &Config, _data: &Path) -> Vec<String> {
        let idle = self.asked && config.search.is_none();
        idle.then(|| "WEB_TIMEOUT_SECONDS has no effect without a [search] section".to_owned())
            .into_iter()
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use crate::{config::Config, settings::given};
    use std::{path::Path, time::Duration};

    #[test]
    fn the_switch_of_the_original_turns_the_search_on_and_off() {
        let file = "format_version=1\nlisten='127.0.0.1:0'\nmodel_profiles_file='models.toml'\n[memory]\nmode='lexical-only'\n";
        let own = format!("{file}[search]\nmode='tavily'\n");
        let applied = |set: &[(&str, &str)], file: &str| {
            let mut config: Config = toml::from_str(file).unwrap();
            let settings = given(set).unwrap();
            settings.apply(&mut config, Path::new("/unused")).unwrap();
            config.search
        };
        assert!(applied(&[], file).is_none());
        for on in [("WEB_MODE", "native"), ("WEB_ENABLED", "true")] {
            let search = applied(&[on], file).unwrap();
            assert!(search.validate().is_ok() && search.bridge() && search.inline());
        }
        assert!(applied(&[("WEB_MODE", "disabled"), ("WEB_ENABLED", "true")], file).is_none());
        let off = applied(&[("WEB_MODE", "disabled")], &own).unwrap();
        assert!(off.mode == crate::model::search::Mode::Disabled);
        assert!(given(&[("WEB_MODE", "somehow")]).is_err());
    }

    #[test]
    fn a_search_has_the_set_time() {
        let timeout = |set: &[(&str, &str)]| given(set).unwrap().web.timeout;
        assert_eq!(timeout(&[]), Duration::from_secs(30));
        assert_eq!(
            timeout(&[("WEB_TIMEOUT_SECONDS", "2.5")]),
            Duration::from_millis(2500)
        );
        assert!(given(&[("WEB_TIMEOUT_SECONDS", "0")]).is_err());
    }
}
