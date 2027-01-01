//! Work protocol storage, and the watchdog's pace.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config};
use std::{path::Path, time::Duration};

const TOTAL: &str = "WORK_PROTOCOL_TOTAL_MAX_BYTES";
const TOTAL_BYTES: i64 = 2 * 1024 * 1024 * 1024;

pub(crate) struct Settings {
    /// How often the watchdog looks. Zero turns it off.
    pub(crate) watchdog_interval: Duration,
    /// How long a state lasts before it is told, and how long a problem is gone before it is over, in milliseconds.
    pub(crate) watchdog_no_progress: i64,
    /// The least time between two private turns with one person, in milliseconds.
    pub(crate) watchdog_pause: i64,
    /// What part of the protocol storage in use is told.
    pub(crate) storage_warn_ratio: f64,
    /// The protocol storage the watchdog measures against. Nothing here refuses a write for it.
    pub(crate) protocol_bytes: i64,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("WORK_PROTOCOL_OBJECT_MAX_BYTES", &["67108864"]),
        Unsupported("WORK_PROTOCOL_DISK_RESERVE_BYTES", &["67108864"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        let interval = "WATCHDOG_CHECK_INTERVAL_SECONDS";
        Ok(Self {
            watchdog_interval: env
                .number(interval, "of at least 0", |seconds| {
                    seconds >= 0.0 && Duration::try_from_secs_f64(seconds).is_ok()
                })?
                .map_or(Duration::from_secs(300), Duration::from_secs_f64),
            watchdog_no_progress: env
                .number("WATCHDOG_NO_PROGRESS_SECONDS", "above 0", |seconds| {
                    seconds > 0.0 && seconds <= 1e12
                })?
                .map_or(900_000, |seconds| (seconds * 1000.0) as i64),
            watchdog_pause: env
                .number(
                    "WATCHDOG_NOTIFY_MIN_INTERVAL_SECONDS",
                    "of at least 0",
                    |seconds| (0.0..=1e12).contains(&seconds),
                )?
                .map_or(1_800_000, |seconds| (seconds * 1000.0) as i64),
            storage_warn_ratio: env
                .number(
                    "WATCHDOG_PROTOCOL_STORAGE_WARN_RATIO",
                    "above 0 and at most 1",
                    |ratio| ratio > 0.0 && ratio <= 1.0,
                )?
                .unwrap_or(0.8),
            protocol_bytes: env.integer(TOTAL, 1..=i64::MAX)?.unwrap_or(TOTAL_BYTES),
        })
    }
    fn notices(&self, _config: &Config, _data: &Path) -> Vec<String> {
        (self.protocol_bytes != TOTAL_BYTES)
            .then(|| {
                format!(
                    "{TOTAL} is only what the watchdog measures against; no write is refused for it"
                )
            })
            .into_iter()
            .collect()
    }
}
