//! One activation can span multiple paid chains. Only a Main in this chain
//! contributes a measured correction, and only for deciding soft maintenance.
use super::compact_public::wire;
use crate::runtime::main::Config;
use serde_json::Value;

#[derive(Default, Clone, Copy)]
pub(crate) struct Measure {
    actual: u64,
    estimated: u64,
}
impl Measure {
    pub(crate) fn prior(cfg: &Config, sent: &Value, usage: Option<&str>) -> Self {
        let Some(input) = usage
            .and_then(|s| serde_json::from_str::<Value>(s).ok())
            .and_then(|u| u["input"].as_u64())
        else {
            return Self::default();
        };
        Self {
            actual: input,
            estimated: wire::estimate(cfg, sent),
        }
    }
    fn delta(self, tokens: u64) -> u64 {
        if self.actual >= self.estimated {
            tokens.saturating_add(self.actual - self.estimated)
        } else {
            tokens.saturating_sub(self.estimated - self.actual)
        }
    }
    pub(crate) fn due(self, cfg: &Config, tokens: u64) -> bool {
        if let Some(set) = crate::settings::get().context.compact_trigger {
            return self.delta(tokens) >= set;
        }
        // Older explicitly configured installations use a local-only watermark.
        if let Some(legacy) = cfg.compact_soft_tokens {
            return tokens >= legacy;
        }
        self.delta(tokens) >= trigger(cfg)
    }
}
fn trigger(cfg: &Config) -> u64 {
    crate::settings::get()
        .context
        .compact_trigger
        .or(cfg.compact_trigger_tokens)
        .unwrap_or(96_000)
}
pub(crate) fn watermark(cfg: &Config) -> Option<u64> {
    let set = crate::settings::get().context.compact_trigger.is_some();
    (set || cfg.compact_soft_tokens.is_none()).then(|| trigger(cfg))
}

#[cfg(test)]
mod tests {
    use super::Measure;
    #[test]
    fn next_main_moves_by_the_local_change_only() {
        let higher = Measure {
            actual: 130,
            estimated: 100,
        };
        assert_eq!(higher.delta(115), 145);
        assert_eq!(higher.delta(93), 123);
        let lower = Measure {
            actual: 75,
            estimated: 100,
        };
        assert_eq!(lower.delta(115), 90);
        assert_eq!(lower.delta(20), 0);
        assert_eq!(Measure::default().delta(115), 115);
        assert_eq!(higher.delta(u64::MAX), u64::MAX);
    }
}
