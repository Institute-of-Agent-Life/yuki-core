//! Reading web pages and searching.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported(
            "WEB_SEARCH_BRIDGE_STATE_PATH",
            &["data/web-search-bridge.sqlite3"],
        ),
        Unsupported("WEB_TIMEOUT_SECONDS", &["180"]),
        Unsupported("WEB_DOH_URL", &[]),
        Unsupported("WEB_SOURCE_RETENTION_DAYS", &["7"]),
        Unsupported("WEB_SEARCH_DEPTH", &["advanced"]),
        Unsupported("WEB_MAX_RETRIES", &["1"]),
        Unsupported("WEB_GLOBAL_CONCURRENCY", &["4"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
