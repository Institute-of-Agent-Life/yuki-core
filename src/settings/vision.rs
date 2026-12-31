//! Images on their way to the model. Main reads them itself and describes new stickers, under upstream's
//! limits for that, and what a plugin asks about pictures under the same ones. A separate vision connection, the
//! model file's `[vision]` or else the variables that name one, takes both when Main cannot see; its other
//! variables change nothing here.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config, media::blob::MAX_BYTES};
use serde_json::{Value, json};
use std::{path::Path, time::Duration};

const KEY: &str = "VISION_API_KEY";
const DOWNLOAD_BYTES: &str = "VISION_MAX_DOWNLOAD_BYTES";
/// What one model request carries of images when neither yuki.toml nor the environment says.
const PREPARED_BYTES: usize = 16_777_216;
/// What a described sticker takes when neither says (upstream's default).
const DESCRIBED_BYTES: usize = 6_291_456;

pub(crate) struct Settings {
    pub(crate) download_timeout: Duration,
    pub(crate) max_download_bytes: usize,
    /// Looks bought in a minute, by who sent the picture and by the group it came in.
    pub(crate) per_person: i64,
    pub(crate) per_group: i64,
    /// Looks waiting for their turn, stickers and plugins counted apart, and how long one waits at most.
    pub(crate) queue_max_pending: i64,
    pub(crate) queue_timeout: Duration,
    /// The separate connection as the model file's `[vision]` would have it, for a file without that section.
    pub(crate) connection: Option<Value>,
    clamped: bool,
    max_prepared_bytes: Option<usize>,
}

impl Settings {
    /// The most that the pictures of one look take.
    pub(crate) fn prepared_bytes(&self) -> usize {
        self.max_prepared_bytes
            .unwrap_or(DESCRIBED_BYTES)
            .min(PREPARED_BYTES)
    }
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("VISION_PROVIDER", &["qwen"]),
        Unsupported("VISION_TIMEOUT_SECONDS", &["120"]),
        Unsupported("VISION_GLOBAL_CONCURRENCY", &["4"]),
        Unsupported("VISION_ALLOW_PRIVATE_URLS", &["false"]),
        Unsupported("VISION_MAX_OUTPUT_TOKENS", &["8192"]),
        Unsupported("VISION_THINKING_ENABLED", &["true"]),
        Unsupported("VISION_THINKING_BUDGET", &["6144"]),
        Unsupported("VISION_MAX_IMAGES_PER_TURN", &["5"]),
        Unsupported("VISION_GIF_MAX_FRAMES", &["8"]),
        Unsupported("VISION_VIDEO_MAX_DURATION_SECONDS", &["600"]),
        Unsupported("VISION_VIDEO_SAMPLE_INTERVAL_SECONDS", &["5"]),
        Unsupported("VISION_VIDEO_MAX_FRAMES", &["16"]),
        Unsupported("VISION_VIDEO_MAX_DOWNLOAD_BYTES", &["209715200"]),
        Unsupported("VISION_MAX_DIMENSION", &["4096"]),
        Unsupported("VISION_MAX_PIXELS", &["16777216"]),
        Unsupported("VISION_ANALYSIS_RETENTION_DAYS", &["7"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        let bytes = |name| -> Result<Option<usize>> {
            Ok(env
                .integer(name, 1..=i64::MAX)?
                .map(usize::try_from)
                .transpose()?)
        };
        let connection = match (env.text("VISION_BASE_URL")?, env.text(KEY)?) {
            (Some(base), Some(_)) if env.boolean("VISION_ENABLED")? == Some(true) => {
                let model = env.text("VISION_MODEL")?;
                Some(json!({"enabled":true,"base_url":base,"api_key_env":KEY,
                    "model":model.unwrap_or_else(|| "qwen3.7-plus".into())}))
            }
            _ => None,
        };
        let download = bytes(DOWNLOAD_BYTES)?.unwrap_or(MAX_BYTES);
        Ok(Self {
            download_timeout: env
                .number(
                    "VISION_MEDIA_DOWNLOAD_TIMEOUT_SECONDS",
                    "above 0 and at most 86400",
                    |seconds| seconds > 0.0 && seconds <= 86400.0,
                )?
                .map_or(Duration::from_secs(120), Duration::from_secs_f64),
            max_download_bytes: download.min(MAX_BYTES),
            per_person: env
                .integer("VISION_PER_USER_REQUESTS_PER_MINUTE", 1..=i64::MAX)?
                .unwrap_or(20),
            per_group: env
                .integer("VISION_PER_GROUP_REQUESTS_PER_MINUTE", 1..=i64::MAX)?
                .unwrap_or(60),
            queue_max_pending: env
                .integer("VISION_QUEUE_MAX_PENDING", 1..=i64::MAX)?
                .unwrap_or(32),
            queue_timeout: env
                .number(
                    "VISION_QUEUE_TIMEOUT_SECONDS",
                    "above 0 and at most 86400",
                    |seconds| seconds > 0.0 && seconds <= 86400.0,
                )?
                .map_or(Duration::from_secs(120), Duration::from_secs_f64),
            // Upstream's default is above it too, and is not worth a notice.
            clamped: download > MAX_BYTES && env.differs(DOWNLOAD_BYTES, &["20971520"]),
            max_prepared_bytes: bytes("VISION_MAX_PREPARED_BYTES")?,
            connection,
        })
    }
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        // The Host's own value written out leaves the profile, and what runs under it, as it was.
        if let (Some(main), Some(bytes)) = (&mut config.main, self.max_prepared_bytes)
            && main.media_max_bytes.unwrap_or(PREPARED_BYTES) != bytes
        {
            main.media_max_bytes = Some(bytes);
        }
        Ok(())
    }
    fn notices(&self, _config: &Config, _data: &Path) -> Vec<String> {
        self.clamped
            .then(|| format!("{DOWNLOAD_BYTES} is above the {MAX_BYTES} bytes this Host stores for one file, which apply"))
            .into_iter()
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::super::given;
    use super::*;

    #[test]
    fn a_download_is_never_larger_than_a_stored_file() {
        for (value, bytes, clamped) in [
            ("100", 100, false),
            ("20971520", MAX_BYTES, false),
            ("30000000", MAX_BYTES, true),
        ] {
            let vision = given(&[(DOWNLOAD_BYTES, value)]).unwrap().vision;
            assert_eq!(
                (vision.max_download_bytes, vision.clamped),
                (bytes, clamped)
            );
        }
        let on = [
            ("VISION_ENABLED", "true"),
            ("VISION_BASE_URL", "https://eye.example/v1"),
            ("VISION_API_KEY", "private-3"),
        ];
        let connection = given(&on).unwrap().vision.connection.unwrap();
        assert_eq!(connection["model"], "qwen3.7-plus");
        assert!(!connection.to_string().contains("private"));
        for missing in 0..on.len() {
            let mut some = on.to_vec();
            some.remove(missing);
            assert!(given(&some).unwrap().vision.connection.is_none());
        }
        let unset = given(&[]).unwrap().vision;
        assert_eq!(unset.max_download_bytes, MAX_BYTES);
        assert_eq!(unset.download_timeout, Duration::from_secs(120));
    }

    #[test]
    fn the_bytes_of_one_request_replace_the_files() {
        let file = "format_version=1\nlisten='127.0.0.1:0'\n[memory]\nmode='lexical-only'\n[main]\nendpoint='http://127.0.0.1:9/v1/chat/completions'\nmodel='m'\nname='Yuki'\nmax_output=128\nroot_slots=8\nmax_input_units=4000\nmerge_ms=2\n";
        for (value, bytes) in [("16777216", None), ("1000", Some(1000))] {
            let mut config: Config = toml::from_str(file).unwrap();
            given(&[("VISION_MAX_PREPARED_BYTES", value)])
                .unwrap()
                .apply(&mut config, Path::new("/unused"))
                .unwrap();
            assert_eq!(config.main.unwrap().media_max_bytes, bytes);
        }
    }
}
