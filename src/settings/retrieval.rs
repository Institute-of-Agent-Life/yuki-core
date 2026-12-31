//! How memories are found, kept in order and layered.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config, memory::embedding::Mode};
use std::path::Path;

pub(crate) struct Settings {
    semantic: Option<bool>,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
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
    fn read(env: &Env) -> Result<Self> {
        Ok(Self {
            semantic: env.boolean("MEMORY_SEMANTIC_ENABLED")?,
        })
    }
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        if self.semantic == Some(false) {
            config.memory.mode = Mode::LexicalOnly;
            config.memory.embedding = None;
        }
        Ok(())
    }
    fn notices(&self, config: &Config, _data: &Path) -> Vec<String> {
        let idle = self.semantic == Some(true) && config.memory.mode == Mode::LexicalOnly;
        idle.then(|| {
            "MEMORY_SEMANTIC_ENABLED has no effect until yuki.toml has [memory.embedding]".into()
        })
        .into_iter()
        .collect()
    }
}
