//! How often people may ask, how long a message may be, how many model calls run at once.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("GLOBAL_LLM_CONCURRENCY", &["4"]),
        Unsupported("PER_USER_REQUESTS_PER_MINUTE", &["10"]),
        Unsupported("PER_GROUP_REQUESTS_PER_MINUTE", &["30"]),
        Unsupported("MAX_INPUT_CHARACTERS", &["4000"]),
        Unsupported("MAX_OUTPUT_CHARACTERS", &["12000"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
