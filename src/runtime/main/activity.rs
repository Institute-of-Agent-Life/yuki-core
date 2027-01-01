//! Process-local turn lifetimes, for read-only Client9 activity projections.
use std::collections::BTreeMap;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tokio::sync::watch;

#[derive(Clone)]
pub(crate) struct Active {
    turns: watch::Sender<BTreeMap<String, i64>>,
    foreground: watch::Sender<Foreground>,
    phases: watch::Sender<BTreeMap<&'static str, Timing>>,
    pub(crate) watchdog: super::watchdog::Signal,
}

struct Foreground {
    running: usize,
    last_activity: Instant,
    generation: u64,
}

impl Default for Active {
    fn default() -> Self {
        Self {
            turns: watch::channel(BTreeMap::new()).0,
            phases: watch::channel(BTreeMap::new()).0,
            watchdog: super::watchdog::Signal::default(),
            foreground: watch::channel(Foreground {
                running: 0,
                last_activity: Instant::now(),
                generation: 0,
            })
            .0,
        }
    }
}
const BOUNDS: [f64; 5] = [0.001, 0.01, 0.1, 1.0, 5.0];

#[derive(Default, serde::Serialize)]
struct Timing {
    count: u64,
    seconds: f64,
    maximum: f64,
    buckets: [u64; 6],
    #[serde(skip)]
    failed: bool,
}

impl Active {
    pub(super) fn record(&self, phase: &'static str, elapsed: Duration, failed: bool) {
        self.phases.send_modify(|phases| {
            let timing = phases.entry(phase).or_default();
            let seconds = elapsed.as_secs_f64();
            timing.count += 1;
            timing.seconds += seconds;
            timing.maximum = timing.maximum.max(seconds);
            timing.buckets[BOUNDS.partition_point(|bound| *bound < seconds)] += 1;
            timing.failed = failed;
        });
    }

    pub(crate) fn runtime_status(&self, enabled: bool, running: bool) -> serde_json::Value {
        use serde_json::json;

        let phases = self.phases.borrow();
        let mut timings = json!({});
        for (name, timing) in phases.iter() {
            timings[*name] = json!(timing);
            timings[*name]["bounds_seconds"] = json!(BOUNDS);
        }
        let error = |name: &'static str| phases.get(name).is_some_and(|t| t.failed).then_some(name);
        // The Rust runner owns selection, the wait poll and schedule settlement.
        // Only phase names may escape. Errors can contain request material.
        json!({
            "enabled":enabled,"chat_admission_enabled":enabled,"running":running,
            "active_scopes":self.turns.borrow().len(),"wait_running":running,
            "last_error_category":error("selection"),"wait_error_category":error("resume"),
            "maintenance_error_category":error("settle_schedules"),"phase_timings":timings
        })
    }

    pub(crate) fn subscribe(&self) -> watch::Receiver<BTreeMap<String, i64>> {
        self.turns.subscribe()
    }

    pub(crate) fn foreground_idle(&self, seconds: u32) -> bool {
        let foreground = self.foreground.borrow();
        foreground.running == 0
            && foreground.last_activity.elapsed() >= Duration::from_secs(u64::from(seconds))
    }

    pub(crate) fn foreground_generation(&self) -> u64 {
        self.foreground.borrow().generation
    }

    pub(crate) async fn foreground_since(&self, generation: u64) {
        let mut watch = self.foreground.subscribe();
        let _ = watch.wait_for(|state| state.generation != generation).await;
    }

    pub(super) fn enter(&self, execution: &str, foreground: bool) -> Turn {
        let started = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_secs() as i64;
        if foreground {
            self.foreground.send_modify(|activity| {
                activity.running += 1;
                activity.last_activity = Instant::now();
                activity.generation = activity.generation.wrapping_add(1);
            });
        }
        self.turns.send_modify(|turns| {
            turns.insert(execution.to_owned(), started);
        });
        Turn(self.clone(), execution.to_owned(), foreground)
    }
}
pub(super) struct Turn(Active, String, bool);
impl Drop for Turn {
    fn drop(&mut self) {
        if self.2 {
            self.0.foreground.send_modify(|activity| {
                activity.running -= 1;
                activity.last_activity = Instant::now();
            });
        }
        self.0.turns.send_modify(|turns| {
            turns.remove(&self.1);
        });
    }
}
