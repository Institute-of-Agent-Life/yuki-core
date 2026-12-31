//! Tool calls, their stored results, and subagents. Unset, a result shows as much as this Host
//! allows, less than upstream's 64000 characters.
use super::{Env, Family, Unsupported};
use crate::{Result, config::Config};
use std::path::Path;

/// What one tool result may show, the bounds of `Config::validate`.
const PAGE: std::ops::RangeInclusive<usize> = 512..=32000;

pub(crate) struct Settings {
    /// AGENT_TOOL_RESULT_MAX_CHARACTERS as written, unless a result budget is set as well.
    characters: Option<usize>,
    /// Read calls of one answer that run at once.
    pub(crate) parallel: usize,
    /// Entries of one list a result shows.
    pub(crate) items: Option<usize>,
    /// Whether what a result leaves out is stored for read_result.
    pub(crate) stores: bool,
    /// Seconds a stored result can be read.
    pub(crate) retention: Option<i64>,
    /// The longest side and the pixels of a screenshot the Manager returns.
    pub(crate) screenshot: Option<(i64, i64)>,
    pub(crate) subagents: bool,
    /// Subtasks that run at once.
    pub(crate) subagent_runs: Option<usize>,
}

fn page(characters: usize) -> usize {
    characters.clamp(*PAGE.start(), *PAGE.end())
}

impl super::Settings {
    /// Characters one tool result shows, when a setting says so.
    pub(crate) fn result_page(&self) -> Option<usize> {
        self.context
            .result_page
            .or(self.tooling.characters.map(page))
    }
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        // Every turn with an effect is a Work here; there is no other way to run one.
        Unsupported("RUNTIME_WORK_ENABLED", &["true"]),
    ];
    fn read(env: &Env) -> Result<Self> {
        let count = |name| -> Result<Option<usize>> {
            Ok(env
                .integer(name, 1..=i64::MAX)?
                .map(usize::try_from)
                .transpose()?)
        };
        let budgeted = env.text("TOOLING_RESULT_TOKEN_BUDGET")?.is_some();
        let side = env.integer("COMPUTER_SCREENSHOT_MAX_DIMENSION", 1..=i64::MAX)?;
        let pixels = env.integer("COMPUTER_SCREENSHOT_MAX_PIXELS", 1..=i64::MAX)?;
        Ok(Self {
            characters: count("AGENT_TOOL_RESULT_MAX_CHARACTERS")?.filter(|_| !budgeted),
            parallel: count("TOOLING_MAX_PARALLEL_CALLS")?.unwrap_or(8),
            items: count("TOOLING_RESULT_ITEM_LIMIT")?,
            stores: env
                .boolean("TOOLING_RESULT_ARTIFACT_ENABLED")?
                .unwrap_or(true),
            retention: env
                .integer("TOOLING_RESULT_ARTIFACT_RETENTION_SECONDS", 1..=i64::MAX)?
                .or(Some(86400)),
            // The Manager takes both or neither; the other one is upstream's, which the Manager has itself.
            screenshot: (side.is_some() || pixels.is_some())
                .then(|| (side.unwrap_or(1568), pixels.unwrap_or(1_150_000))),
            subagents: env.boolean("SUBAGENTS_ENABLED")?.unwrap_or(true),
            subagent_runs: count("SUBAGENT_CONCURRENCY")?.or(Some(2)),
        })
    }
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        if let (Some(main), Some(characters)) = (&mut config.main, self.characters) {
            main.result_page_budget = Some(page(characters));
        }
        Ok(())
    }
    fn notices(&self, _config: &Config, _data: &Path) -> Vec<String> {
        // Upstream's default is above the bound as well, and copying it is no request for more.
        let bounded = self
            .characters
            .is_some_and(|count| count != 64000 && !PAGE.contains(&count));
        bounded
            .then(|| {
                format!(
                    "AGENT_TOOL_RESULT_MAX_CHARACTERS is kept between {} and {} here",
                    PAGE.start(),
                    PAGE.end()
                )
            })
            .into_iter()
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use crate::settings::given;

    #[test]
    fn a_result_budget_comes_before_the_character_limit() {
        let characters = ("AGENT_TOOL_RESULT_MAX_CHARACTERS", "900");
        assert_eq!(given(&[characters]).unwrap().tooling.characters, Some(900));
        let both = given(&[characters, ("TOOLING_RESULT_TOKEN_BUDGET", "700")]).unwrap();
        assert_eq!(both.tooling.characters, None);
    }

    #[test]
    fn a_screenshot_has_both_bounds_or_none() {
        assert_eq!(given(&[]).unwrap().tooling.screenshot, None);
        for (name, bounds) in [
            ("COMPUTER_SCREENSHOT_MAX_DIMENSION", (900, 1_150_000)),
            ("COMPUTER_SCREENSHOT_MAX_PIXELS", (1568, 900)),
        ] {
            assert_eq!(
                given(&[(name, "900")]).unwrap().tooling.screenshot,
                Some(bounds)
            );
        }
    }
}
