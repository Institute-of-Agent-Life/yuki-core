//! How memories are found, kept in order and layered.
use super::{Env, Family, Unsupported};
use crate::{
    Result,
    config::Config,
    memory::{embedding::Mode, rank::Fusion},
};
use std::path::Path;

/// More words than this in one full-text expression only make it deeper; the result is the same.
const QUERY_TERMS: usize = 64;

pub(crate) struct Settings {
    semantic: Option<bool>,
    /// How many facts the word search keeps before ranking, and how many the vector search does.
    pub(crate) lexical_candidates: usize,
    pub(crate) semantic_candidates: usize,
    /// How many memories search_memory returns when the call names no limit.
    pub(crate) context_limit: usize,
    /// How many words one full-text expression carries. Every word is searched whatever it is.
    pub(crate) query_terms: usize,
    pub(crate) fusion: Fusion,
    /// How many skills each directory of the prompt lists after a Dream. A pinned one always stays.
    pub(crate) skill_seats: usize,
    /// How many group sets, episode indexes and profiles one Dream compares.
    pub(crate) selections: i64,
}

impl Settings {
    /// Whether a search asks the vector index too, where there is one.
    pub(crate) fn semantic(&self) -> bool {
        self.semantic != Some(false)
    }
}

fn count(env: &Env, name: &str, most: i64, unset: usize) -> Result<usize> {
    Ok(env
        .integer(name, 1..=most)?
        .map(usize::try_from)
        .transpose()?
        .unwrap_or(unset))
}

fn weight(env: &Env, name: &str) -> Result<f64> {
    Ok(env
        .number(name, "from 0 to 1000000", |weight| {
            (0.0..=1e6).contains(&weight)
        })?
        .unwrap_or(1.0))
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("MEMORY_RETRIEVAL_ENABLED", &["true"]),
        Unsupported("MEMORY_OVERVIEW_LIMIT_PER_ENTITY", &["10"]),
        Unsupported("MEMORY_MAINTENANCE_ENABLED", &["true"]),
        Unsupported("MEMORY_MAINTENANCE_INTERVAL_SECONDS", &["300"]),
        Unsupported("MEMORY_MAINTENANCE_BATCH_LIMIT", &["100"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        Ok(Self {
            semantic: env.boolean("MEMORY_SEMANTIC_ENABLED")?,
            lexical_candidates: count(env, "MEMORY_LEXICAL_CANDIDATE_LIMIT", 10_000, 50)?,
            semantic_candidates: count(env, "MEMORY_SEMANTIC_CANDIDATE_LIMIT", 10_000, 50)?,
            // One search_memory call may ask for 100 at most.
            context_limit: count(env, "MEMORY_CONTEXT_LIMIT_PER_ENTITY", 100, 4)?,
            query_terms: count(env, "MEMORY_QUERY_TERM_LIMIT", i64::MAX, 12)?.min(QUERY_TERMS),
            skill_seats: count(env, "MEMORY_SKILL_DIRECTORY_SEATS", 1_000_000, 30)?,
            selections: env
                .integer(
                    "MEMORY_RESIDENT_MAX_SELECTIONS_PER_RUN",
                    1..=i64::from(u32::MAX),
                )?
                .unwrap_or(24),
            fusion: Fusion {
                lexical: weight(env, "MEMORY_HYBRID_LEXICAL_WEIGHT")?,
                semantic: weight(env, "MEMORY_HYBRID_SEMANTIC_WEIGHT")?,
                k: count(env, "MEMORY_HYBRID_RRF_K", 1_000_000, 60)? as f64,
            },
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
            "MEMORY_SEMANTIC_ENABLED has no effect until yuki.toml has [memory.embedding] or MEMORY_EMBEDDING_BASE_URL and MEMORY_EMBEDDING_API_KEY are set".into()
        })
        .into_iter()
        .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::super::given;

    #[test]
    fn the_words_of_one_expression_stay_within_what_sqlite_parses() {
        for (value, words) in [("1", 1), ("12", 12), ("100000", 64)] {
            let settings = given(&[("MEMORY_QUERY_TERM_LIMIT", value)]).unwrap();
            assert_eq!(settings.retrieval.query_terms, words);
        }
        assert_eq!(given(&[]).unwrap().retrieval.query_terms, 12);
    }
}
