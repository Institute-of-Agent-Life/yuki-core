//! Searching the web. Reading a page is a plugin's, with its own resolver and retries.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config};
use std::{path::Path, time::Duration};

pub(crate) struct Settings {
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
        let seconds = env.number("WEB_TIMEOUT_SECONDS", "above 0", |number| number > 0.0)?;
        Ok(Self {
            // An hour is longer than any search; the bound keeps the value a valid time.
            timeout: Duration::from_secs_f64(seconds.unwrap_or(180.0).min(3600.0)),
            asked: seconds.is_some_and(|seconds| seconds != 180.0),
        })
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
    use crate::settings::given;
    use std::time::Duration;

    #[test]
    fn a_search_has_the_set_time() {
        let timeout = |set: &[(&str, &str)]| given(set).unwrap().web.timeout;
        assert_eq!(timeout(&[]), Duration::from_secs(180));
        assert_eq!(
            timeout(&[("WEB_TIMEOUT_SECONDS", "2.5")]),
            Duration::from_millis(2500)
        );
        assert!(given(&[("WEB_TIMEOUT_SECONDS", "0")]).is_err());
    }
}
