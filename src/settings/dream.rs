//! Limits of the memory plugin's Dream runs.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("MEMORY_DREAM_SIMILARITY_THRESHOLD", &["0.70"]),
        Unsupported("MEMORY_DREAM_MAX_CLUSTER_SIZE", &["6"]),
        Unsupported("MEMORY_DREAM_MAX_INPUT_CHARACTERS", &["24000"]),
        Unsupported("MEMORY_DREAM_EVIDENCE_PER_FACT", &["2"]),
        Unsupported("MEMORY_DREAM_EVIDENCE_EXCERPT_CHARACTERS", &["300"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
