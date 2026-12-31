//! The memory embedding worker.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("MEMORY_EMBEDDING_REQUEST_TIMEOUT_SECONDS", &["20"]),
        Unsupported("MEMORY_EMBEDDING_MAX_TEXT_CHARACTERS", &["4000"]),
        Unsupported("MEMORY_EMBEDDING_WORKER_ENABLED", &["true"]),
        Unsupported("MEMORY_EMBEDDING_WORKER_INTERVAL_SECONDS", &["5"]),
        Unsupported("MEMORY_EMBEDDING_WORKER_CLAIM_LIMIT", &["100"]),
        Unsupported("MEMORY_EMBEDDING_RETRY_INITIAL_SECONDS", &["30"]),
        Unsupported("MEMORY_EMBEDDING_HTTP_CONCURRENCY", &["2"]),
        Unsupported("MEMORY_EMBEDDING_QUERY_CACHE_TTL_SECONDS", &["600"]),
        Unsupported("MEMORY_EMBEDDING_QUERY_CACHE_MAX_ENTRIES", &["512"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
