//! How often people may ask, how long a message may be, how many model calls run at once.
//! Unset, each is as upstream has it.
use super::{Env, Family};
use crate::Result;

pub(crate) struct Settings {
    /// Model calls in flight at once, of every kind.
    pub(crate) model_calls: Option<usize>,
    /// Messages Main answers within a minute.
    pub(crate) per_user: Option<i64>,
    pub(crate) per_group: Option<i64>,
    pub(crate) input_characters: Option<usize>,
    /// Characters a turn's final text keeps.
    pub(crate) output_characters: Option<usize>,
}

impl Family for Settings {
    fn read(env: &Env) -> Result<Self> {
        let most = tokio::sync::Semaphore::MAX_PERMITS as i64;
        Ok(Self {
            model_calls: env
                .integer("GLOBAL_LLM_CONCURRENCY", 1..=most)?
                .map(usize::try_from)
                .transpose()?
                .or(Some(4)),
            per_user: env
                .integer("PER_USER_REQUESTS_PER_MINUTE", 1..=i64::MAX)?
                .or(Some(10)),
            per_group: env
                .integer("PER_GROUP_REQUESTS_PER_MINUTE", 1..=i64::MAX)?
                .or(Some(30)),
            input_characters: env
                .integer("MAX_INPUT_CHARACTERS", 1..=i64::MAX)?
                .map(usize::try_from)
                .transpose()?
                .or(Some(4000)),
            output_characters: env
                .integer("MAX_OUTPUT_CHARACTERS", 1..=i64::MAX)?
                .map(usize::try_from)
                .transpose()?
                .or(Some(12_000)),
        })
    }
}
