//! Work protocol storage, and the watchdog that reports a stopped task.
use super::{Env, Family, Unsupported};
use crate::Result;
use std::time::Duration;

pub(crate) struct Settings {
    /// How often the watchdog looks for stopped tasks. Zero turns it off.
    pub(crate) watchdog_interval: Duration,
    /// The least time between two reports to one person, in milliseconds. Unset, there is none.
    pub(crate) watchdog_pause: Option<i64>,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("WORK_PROTOCOL_TOTAL_MAX_BYTES", &["2147483648"]),
        Unsupported("WORK_PROTOCOL_OBJECT_MAX_BYTES", &["67108864"]),
        Unsupported("WORK_PROTOCOL_DISK_RESERVE_BYTES", &["67108864"]),
        Unsupported("WATCHDOG_NO_PROGRESS_SECONDS", &["900"]),
        Unsupported("WATCHDOG_PROTOCOL_STORAGE_WARN_RATIO", &["0.8"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        let interval = "WATCHDOG_CHECK_INTERVAL_SECONDS";
        Ok(Self {
            watchdog_interval: env
                .number(interval, "of at least 0", |seconds| {
                    seconds >= 0.0 && Duration::try_from_secs_f64(seconds).is_ok()
                })?
                .map_or(Duration::from_secs(300), Duration::from_secs_f64),
            watchdog_pause: env
                .number(
                    "WATCHDOG_NOTIFY_MIN_INTERVAL_SECONDS",
                    "of at least 0",
                    |seconds| (0.0..=1e12).contains(&seconds),
                )?
                .map(|seconds| (seconds * 1000.0) as i64),
        })
    }
}
