//! Limits of the memory plugin's Dream runs.
use super::{Env, Family};
use crate::Result;

pub(crate) struct Settings {
    /// Off, no Dream runs and none is made up for later.
    pub(crate) enabled: bool,
    pub(crate) hour: u32,
    pub(crate) zone: String,
    pub(crate) clusters: usize,
    pub(crate) calls: i64,
    pub(crate) output: i64,
    /// How alike two vectors must be for their facts to be compared.
    pub(crate) threshold: f64,
    pub(crate) cluster: usize,
    pub(crate) characters: usize,
    pub(crate) evidence: usize,
    pub(crate) excerpt: usize,
}

impl Family for Settings {
    fn read(env: &Env) -> Result<Self> {
        let most = i64::from(u32::MAX);
        let count = |name: &str, unset: usize| -> Result<usize> {
            Ok(env
                .integer(name, 1..=most)?
                .map(usize::try_from)
                .transpose()?
                .unwrap_or(unset))
        };
        Ok(Self {
            enabled: env.boolean("MEMORY_DREAM_ENABLED")?.unwrap_or(true),
            hour: env
                .integer("MEMORY_DREAM_SCHEDULE_HOUR", 0..=23)?
                .map(u32::try_from)
                .transpose()?
                .unwrap_or(5),
            zone: super::context::timezone(env, "MEMORY_DREAM_TIMEZONE")?
                .unwrap_or_else(|| "Asia/Shanghai".into()),
            clusters: count("MEMORY_DREAM_MAX_CLUSTERS_PER_RUN", 48)?,
            calls: env
                .integer("MEMORY_DREAM_MAX_MODEL_CALLS_PER_RUN", 1..=most)?
                .unwrap_or(48),
            output: env
                .integer("MEMORY_DREAM_MAX_OUTPUT_TOKENS", 1..=most)?
                .unwrap_or(16384),
            threshold: env
                .number(
                    "MEMORY_DREAM_SIMILARITY_THRESHOLD",
                    "from -1 to 1",
                    |value| (-1.0..=1.0).contains(&value),
                )?
                .unwrap_or(0.70),
            cluster: count("MEMORY_DREAM_MAX_CLUSTER_SIZE", 6)?,
            characters: count("MEMORY_DREAM_MAX_INPUT_CHARACTERS", 24_000)?,
            evidence: count("MEMORY_DREAM_EVIDENCE_PER_FACT", 2)?,
            excerpt: count("MEMORY_DREAM_EVIDENCE_EXCERPT_CHARACTERS", 300)?,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::super::given;

    #[test]
    fn an_unset_dream_runs_as_upstreams_does() {
        let dream = given(&[]).unwrap().dream;
        assert!(dream.enabled);
        assert_eq!((dream.hour, dream.zone.as_str()), (5, "Asia/Shanghai"));
        assert_eq!((dream.clusters, dream.calls, dream.cluster), (48, 48, 6));
        assert_eq!(
            (dream.characters, dream.evidence, dream.excerpt),
            (24_000, 2, 300)
        );
        let dream = given(&[
            ("MEMORY_DREAM_ENABLED", "false"),
            ("MEMORY_DREAM_SIMILARITY_THRESHOLD", "0.8"),
        ])
        .unwrap()
        .dream;
        assert!(!dream.enabled && (dream.threshold - 0.8).abs() < 1e-9);
        assert!(given(&[("MEMORY_DREAM_SIMILARITY_THRESHOLD", "2")]).is_err());
        assert!(given(&[("MEMORY_DREAM_SCHEDULE_HOUR", "24")]).is_err());
    }
}
