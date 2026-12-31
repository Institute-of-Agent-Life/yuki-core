//! How memories are found, kept in order and layered.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("MEMORY_SEMANTIC_ENABLED", &["true"]),
        Unsupported("MEMORY_RETRIEVAL_ENABLED", &["true"]),
        Unsupported("MEMORY_LEXICAL_CANDIDATE_LIMIT", &["50"]),
        Unsupported("MEMORY_CONTEXT_LIMIT_PER_ENTITY", &["4"]),
        Unsupported("MEMORY_OVERVIEW_LIMIT_PER_ENTITY", &["10"]),
        Unsupported("MEMORY_QUERY_TERM_LIMIT", &["12"]),
        Unsupported("MEMORY_SEMANTIC_CANDIDATE_LIMIT", &["50"]),
        Unsupported("MEMORY_HYBRID_LEXICAL_WEIGHT", &["1"]),
        Unsupported("MEMORY_HYBRID_SEMANTIC_WEIGHT", &["1"]),
        Unsupported("MEMORY_HYBRID_RRF_K", &["60"]),
        Unsupported("MEMORY_MAINTENANCE_ENABLED", &["true"]),
        Unsupported("MEMORY_MAINTENANCE_INTERVAL_SECONDS", &["300"]),
        Unsupported("MEMORY_MAINTENANCE_BATCH_LIMIT", &["100"]),
        Unsupported("MEMORY_RESIDENT_MAX_SELECTIONS_PER_RUN", &["24"]),
        Unsupported("MEMORY_SKILL_DIRECTORY_SEATS", &["30"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
