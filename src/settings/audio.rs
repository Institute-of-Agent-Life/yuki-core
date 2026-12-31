//! Speech recognition of incoming voice messages.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config, media::blob::MAX_BYTES};
use std::{path::Path, time::Duration};

/// The connection is a plugin's: `[main] audio_processor` names it and its route has the model.
const CONNECTION: [Unsupported; 4] = [
    Unsupported("ASR_PROTOCOL", &["chat_completions"]),
    Unsupported("ASR_BASE_URL", &[]),
    Unsupported("ASR_API_KEY", &[]),
    Unsupported("ASR_MODEL", &["qwen3-asr-flash"]),
];

pub(crate) struct Settings {
    idle: Vec<&'static str>,
    disabled: bool,
    /// For all the recordings of one turn, waiting for a place included.
    pub(crate) timeout: Option<Duration>,
    pub(crate) max_bytes: usize,
    /// How many recordings are transcribed at once.
    pub(crate) concurrency: usize,
    /// How many may be under way or waiting for a place.
    pub(crate) pending: Option<usize>,
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] =
        &[Unsupported("ASR_MAX_DURATION_SECONDS", &["180"])];
    fn read(env: &Env) -> Result<Self> {
        let disabled = env.boolean("ASR_ENABLED")? == Some(false);
        Ok(Self {
            idle: CONNECTION
                .iter()
                .filter(|item| env.differs(item.0, item.1))
                .map(|item| item.0)
                .collect(),
            disabled,
            timeout: env
                .number(
                    "ASR_TIMEOUT_SECONDS",
                    "above 0 and at most 180",
                    |seconds| seconds > 0.0 && seconds <= 180.0,
                )?
                .map(Duration::from_secs_f64)
                .or(Some(Duration::from_secs(60))),
            // Upstream allows 20 MiB, and one stored file here holds 16.
            max_bytes: env
                .integer("ASR_MAX_DOWNLOAD_BYTES", 1..=20_971_520)?
                .map(usize::try_from)
                .transpose()?
                .map_or(10_485_760, |bytes| bytes.min(MAX_BYTES)),
            concurrency: env
                .integer("ASR_GLOBAL_CONCURRENCY", 1..=16)?
                .map(usize::try_from)
                .transpose()?
                .unwrap_or(2),
            pending: env
                .integer("ASR_QUEUE_MAX_PENDING", 1..=64)?
                .map(usize::try_from)
                .transpose()?
                .or(Some(8)),
        })
    }
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        if self.disabled
            && let Some(main) = &mut config.main
        {
            main.audio_processor = None;
        }
        Ok(())
    }
    fn notices(&self, _config: &Config, _data: &Path) -> Vec<String> {
        self.idle
            .iter()
            .map(|name| {
                format!("{name} has no effect: the plugin that [main] audio_processor names has the speech model")
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::super::given;
    use super::*;

    #[test]
    fn limits_replace_the_hosts_own_and_a_key_is_named_only() {
        let unset = given(&[]).unwrap().audio;
        assert_eq!((unset.concurrency, unset.pending), (2, Some(8)));
        assert_eq!(
            (unset.timeout, unset.max_bytes),
            (Some(Duration::from_secs(60)), 10_485_760)
        );
        let set = given(&[
            ("ASR_GLOBAL_CONCURRENCY", "3"),
            ("ASR_QUEUE_MAX_PENDING", "8"),
            ("ASR_MAX_DOWNLOAD_BYTES", "20971520"),
            ("ASR_API_KEY", "private-9"),
        ])
        .unwrap()
        .audio;
        assert_eq!((set.concurrency, set.pending), (3, Some(8)));
        assert_eq!(set.max_bytes, MAX_BYTES);
        assert_eq!(set.idle, ["ASR_API_KEY"]);
    }
}
