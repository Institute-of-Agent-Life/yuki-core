//! Preparing images and video for the vision model.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported("VISION_TIMEOUT_SECONDS", &["120"]),
        Unsupported("VISION_GLOBAL_CONCURRENCY", &["4"]),
        Unsupported("VISION_QUEUE_MAX_PENDING", &["32"]),
        Unsupported("VISION_QUEUE_TIMEOUT_SECONDS", &["120"]),
        Unsupported("VISION_MEDIA_DOWNLOAD_TIMEOUT_SECONDS", &["120"]),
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
        Unsupported("VISION_MAX_DOWNLOAD_BYTES", &["20971520"]),
        Unsupported("VISION_MAX_PREPARED_BYTES", &["16777216"]),
        Unsupported("VISION_MAX_DIMENSION", &["4096"]),
        Unsupported("VISION_MAX_PIXELS", &["16777216"]),
        Unsupported("VISION_PER_USER_REQUESTS_PER_MINUTE", &["20"]),
        Unsupported("VISION_PER_GROUP_REQUESTS_PER_MINUTE", &["60"]),
        Unsupported("VISION_ANALYSIS_RETENTION_DAYS", &["7"]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
