//! What one turn may hold: the compaction trigger, the clock it reads, result pages, frames and
//! search results.
use super::{Env, Family};
use crate::{Result, config::Config};
use std::path::Path;

pub(crate) struct Settings {
    pub(crate) compact_trigger: Option<u64>,
    timezone: Option<String>,
    pub(crate) result_page: Option<usize>,
    pub(crate) frames: Option<usize>,
    pub(crate) search_results: Option<usize>,
}

/// An IANA zone's name.
pub(super) fn timezone(env: &Env, name: &str) -> Result<Option<String>> {
    let zone = env.text(name)?;
    if zone
        .as_ref()
        .is_some_and(|zone| zone.parse::<chrono_tz::Tz>().is_err())
    {
        return Err(crate::refused(format!(
            "{name} must be a valid IANA timezone"
        )));
    }
    Ok(zone)
}

impl Family for Settings {
    fn read(env: &Env) -> Result<Self> {
        let count = |name, range| -> Result<Option<usize>> {
            Ok(env.integer(name, range)?.map(usize::try_from).transpose()?)
        };
        Ok(Self {
            compact_trigger: env
                .integer("CONTEXT_COMPACT_TRIGGER_TOKENS", 1..=i64::MAX)?
                .map(u64::try_from)
                .transpose()?,
            timezone: timezone(env, "DEFAULT_TIMEZONE")?,
            // The Host's own bounds, narrower than upstream's: a page outside them is refused
            // by `Config::validate` too, which cannot name the variable.
            result_page: count("TOOLING_RESULT_TOKEN_BUDGET", 512..=32000)?,
            frames: count("VISION_MAX_FRAMES_PER_TURN", 1..=i64::MAX)?,
            search_results: count("WEB_SEARCH_MAX_RESULTS", 1..=20)?,
        })
    }
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        if let Some(main) = &mut config.main {
            if self.compact_trigger.is_some() {
                main.compact_trigger_tokens = self.compact_trigger;
                main.compact_soft_tokens = None;
            }
            if self.result_page.is_some() {
                main.result_page_budget = self.result_page;
            }
            if self.frames.is_some() {
                main.vision_max_frames_per_turn = self.frames;
            }
            if self.timezone.is_some() {
                main.timezone.clone_from(&self.timezone);
            }
        }
        if let Some(extraction) = &mut config.extraction
            && self.timezone.is_some()
        {
            extraction.profile.timezone.clone_from(&self.timezone);
        }
        if let (Some(search), Some(count)) = (&mut config.search, self.search_results) {
            search.max_results = count;
        }
        Ok(())
    }
    fn notices(&self, config: &Config, _data: &Path) -> Vec<String> {
        let idle = config.search.is_none() && self.search_results.is_some_and(|count| count != 5);
        idle.then(|| "WEB_SEARCH_MAX_RESULTS has no effect without a [search] section".to_owned())
            .into_iter()
            .collect()
    }
}
