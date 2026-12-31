//! Logs, execution traces and model statistics.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings {
    /// Unset, trace entries keep the database's 30 days.
    pub(crate) trace_days: Option<i64>,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("LOG_LEVEL", &["INFO"]),
        Unsupported("EXECUTION_TRACE_MAX_PAYLOAD_BYTES", &["16777216"]),
        Unsupported("MODEL_STATS_RECENT_ERROR_LIMIT", &["5"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        Ok(Self {
            trace_days: env.integer("EXECUTION_TRACE_RETENTION_DAYS", 1..=365)?,
        })
    }
}
