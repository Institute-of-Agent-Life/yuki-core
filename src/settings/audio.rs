//! Speech recognition of incoming voice messages.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("ASR_TIMEOUT_SECONDS", &["60"]),
        Unsupported("ASR_MAX_DOWNLOAD_BYTES", &["10485760"]),
        Unsupported("ASR_MAX_DURATION_SECONDS", &["180"]),
        Unsupported("ASR_GLOBAL_CONCURRENCY", &["2"]),
        Unsupported("ASR_QUEUE_MAX_PENDING", &["8"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
