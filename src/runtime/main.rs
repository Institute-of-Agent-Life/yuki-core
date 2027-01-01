pub(crate) mod activity;
pub(crate) mod audio;
mod domain;
#[cfg(test)]
pub(crate) use domain::admit_human;
pub(crate) use domain::{human_text as event_text, window};
mod observed;
pub(crate) mod quiet;
mod reply_hint;
mod self_report;
mod step;
pub(crate) use step::hold as hold_original;
pub(crate) mod transport;
pub(crate) mod wakeup;
pub(crate) mod watchdog;
use crate::{
    Result,
    store::{Mutation, Store},
};
use clap::Subcommand;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use sqlx::{Row, SqliteConnection};
use std::{
    collections::{HashMap, HashSet},
    path::PathBuf,
    sync::Arc,
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio::sync::watch;

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub profile_task: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub attachment_processor: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub audio_processor: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub profile_binding: Option<crate::model::profile_store::runtime::Binding>,
    #[serde(skip)]
    pub credentials: Option<Arc<crate::model::profile_store::runtime::Credentials>>,
    #[serde(default, skip_serializing_if = "crate::model::wire::Protocol::is_chat")]
    pub protocol: crate::model::wire::Protocol,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_choice: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reasoning_effort: Option<String>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub messages_thinking: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub thinking_budget: Option<i64>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub gemini_mixed_tools: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub native_web_search: bool,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub vision_input: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub vision_max_frames_per_turn: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub media_max_bytes: Option<usize>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub bridge_search: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub bridge_search_limit: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub result_page_budget: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub result_storage_bytes: Option<i64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub timezone: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub compact_soft_tokens: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub compact_trigger_tokens: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_input_tokens: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub context_window: Option<u64>,
    pub endpoint: String,
    pub model: String,
    pub name: String,
    pub merge_ms: i64,
    pub root_slots: i64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub root_tool_calls: Option<i64>,
    pub max_input_units: i64,
    pub max_output: i64,
    #[serde(default)]
    pub allow_remote: bool,
    pub key_env: Option<String>,
    pub binding_endpoint: Option<String>,
    /// v63's switch for Code's projection. Code is retired: absent or false still loads, true is
    /// refused so no one believes it still runs.
    #[serde(default, skip_serializing)]
    pub code_projection: Option<bool>,
    /// The contract a profile read in v63's shape was pinned under; its bytes, not this
    /// serialization, are what that contract hashes.
    #[serde(skip)]
    pub pinned_contract: Option<String>,
}
impl Config {
    pub fn contract(&self) -> String {
        if let Some(pinned) = &self.pinned_contract {
            return pinned.clone();
        }
        let mut hashed = self.clone();
        hashed.untime();
        format!(
            "chat-v1:{:x}",
            Sha256::digest(serde_json::to_vec(&hashed).expect("profile serializes"))
        )
    }
    /// Leaves out how long connecting may take: that changes nothing a model is sent, so what was begun under
    /// one time goes on under another (oracle: `connect_timeout_seconds` is never part of a revision).
    fn untime(&mut self) {
        let Some(binding) = &mut self.profile_binding else {
            return;
        };
        if let Some(profile) = binding.profile.as_object_mut() {
            profile.remove("connect_timeout_seconds");
        }
        if let Some(search) = &mut binding.search_profile {
            search.untime();
        }
        binding.fallbacks.iter_mut().for_each(Self::untime);
    }
    /// A pinned profile as stored. Its bytes must hash to `contract`, whichever surface wrote
    /// them, but for the connect timeouts they hold. v63 also wrote Code's two settings; Code is
    /// retired, so they are read and dropped, and the profile keeps the contract it was paid under.
    pub fn stored(value: &str, contract: &str) -> Result<Self> {
        let whole = format!("chat-v1:{:x}", Sha256::digest(value.as_bytes())) == contract;
        if let Ok(mut cfg) = serde_json::from_str::<Self>(value)
            && serde_json::to_string(&cfg)? == value
        {
            if cfg.contract() == contract {
                return Ok(cfg);
            }
            if whole {
                // Pinned while a connect timeout was still part of the contract.
                cfg.pinned_contract = Some(contract.to_owned());
                return Ok(cfg);
            }
        }
        if !whole {
            return Err("original_profile_unavailable".into());
        }
        if let Ok(cfg) = serde_json::from_str::<Self>(value)
            && cfg.contract() == contract
        {
            return Ok(cfg);
        }
        let mut v63: serde_json::Map<String, Value> = serde_json::from_str(value)?;
        let projection = v63.remove("code_projection");
        let tool = v63.remove("code_tool");
        if (projection.is_none() && tool.is_none())
            || projection.is_some_and(|v| !v.is_boolean())
            || tool.is_some_and(|v| !(v.is_string() || v.is_null()))
        {
            return Err("original_profile_unavailable".into());
        }
        let rest = Value::Object(v63);
        let mut cfg: Self = serde_json::from_value(rest.clone())?;
        // Only Code's two settings may set a v63 profile apart from contract 41's own shape.
        if serde_json::to_value(&cfg)? != rest {
            return Err("original_profile_unavailable".into());
        }
        cfg.pinned_contract = Some(contract.to_owned());
        Ok(cfg)
    }
    pub fn validate(&self) -> Result<()> {
        if self.vision_max_frames_per_turn == Some(0) || self.media_max_bytes == Some(0) {
            return Err("image limits must be positive".into());
        }
        if self.compact_soft_tokens.is_some() && self.compact_trigger_tokens.is_some() {
            return Err(
                "choose either compact_trigger_tokens or legacy compact_soft_tokens".into(),
            );
        }
        if self.code_projection == Some(true) {
            return Err(
                "code_projection is retired with Code; remove it or set it to false".into(),
            );
        }
        if self.audio_processor.as_deref().is_some_and(|name| {
            name.is_empty() || name.len() > 128 || name.chars().any(char::is_whitespace)
        }) {
            return Err("invalid configured audio processor".into());
        }
        if self
            .profile_task
            .as_deref()
            .is_some_and(|task| !crate::model::profile_store::task_supported(task))
        {
            return Err("unsupported_model_task".into());
        }
        if (self.messages_thinking || self.thinking_budget.is_some())
            && !self.protocol.is_messages()
        {
            return Err("Messages thinking profile requires Messages protocol".into());
        }
        if self
            .thinking_budget
            .is_some_and(|n| n < 1024 || n >= self.max_output || self.reasoning_effort.is_some())
        {
            return Err("Messages manual budget must fit below max tokens and cannot specify adaptive effort".into());
        }
        if self.result_page_budget == Some(0) || self.result_storage_bytes.is_some_and(|n| n < 0) {
            return Err("invalid tool result storage or page budget".into());
        }
        if let Some(zone) = &self.timezone {
            zone.parse::<chrono_tz::Tz>()?;
        }
        if [
            self.compact_soft_tokens,
            self.compact_trigger_tokens,
            self.max_input_tokens,
            self.context_window,
        ]
        .into_iter()
        .flatten()
        .any(|n| n == 0)
        {
            return Err("configured context capacities must be positive".into());
        }
        if self.protocol.is_chat()
            && (self.native_web_search
                || self.tool_choice.is_some()
                || self.reasoning_effort.is_some())
        {
            return Err("Responses preferences require a Responses profile".into());
        }
        if self.tool_choice.as_deref().is_some_and(|v| {
            !matches!(v, "auto" | "none" | "required")
                && crate::tools::contract::Builtin::from_name(v).is_none()
        }) {
            return Err("unknown provider tool selection".into());
        }
        if self
            .reasoning_effort
            .as_ref()
            .is_some_and(|v| v.trim().is_empty())
        {
            return Err("empty reasoning effort".into());
        }
        let url = reqwest::Url::parse(&self.endpoint)?;
        if self.gemini_mixed_tools && !self.protocol.is_gemini() {
            return Err("mixed Google Search profile requires GenerateContent".into());
        }
        if self.protocol.is_gemini() {
            let model = self.model.strip_prefix("models/").unwrap_or(&self.model);
            if model.is_empty()
                || !url
                    .path()
                    .ends_with(&format!("/models/{model}:generateContent"))
            {
                return Err(
                    "GenerateContent endpoint must select the original configured model".into(),
                );
            }
        }
        let local = url
            .host_str()
            .and_then(|h| h.trim_matches(['[', ']']).parse::<std::net::IpAddr>().ok())
            .is_some_and(|ip| ip.is_loopback());
        if !url.username().is_empty()
            || url.password().is_some()
            || url.fragment().is_some()
            || url.query().is_some()
            // The operator chose this address: a model on the local network answers plain http.
            || !matches!(url.scheme(), "http" | "https")
            || !(self.allow_remote || local && url.scheme() == "http")
        {
            return Err(
                "Main requires an HTTP(S) endpoint without credentials, query or fragment, and allow_remote unless it is http on loopback".into(),
            );
        }
        if self.model.trim().is_empty()
            || !(0..=60000).contains(&self.merge_ms)
            || self.root_slots <= 0
            || self.root_tool_calls.is_some_and(|n| n < 0)
            || self.max_output <= 0
            || self.max_input_units < self.max_output
        {
            return Err("invalid Main profile or budget".into());
        }
        if let Some(binding) = &self.binding_endpoint {
            let u = reqwest::Url::parse(binding)?;
            if u.scheme() != "http"
                || u.host_str()
                    .and_then(|h| h.parse::<std::net::IpAddr>().ok())
                    .is_none_or(|ip| !ip.is_loopback())
                || !u.username().is_empty()
                || u.password().is_some()
            {
                return Err("synthetic effect peer must be on loopback".into());
            }
        }
        Ok(())
    }
}
#[derive(Subcommand, Deserialize, Serialize)]
#[serde(tag = "method", rename_all = "snake_case", deny_unknown_fields)]
pub enum Action {
    /// Allow reports to an existing private route. Omit entry to revoke.
    ProactiveRoute {
        person: String,
        entry: Option<String>,
    },
    Register {
        kind: String,
        id: String,
        conversation: String,
        #[arg(long)]
        parent: Option<String>,
    },
    Trigger {
        id: String,
        key: String,
        body: String,
    },
    Revoke {
        id: String,
    },
    Inspect {
        execution: String,
    },
}

pub(crate) async fn delegate(
    conn: &mut SqliteConnection,
    cfg: &Config,
    registration: Action,
    key: &str,
    goal: &str,
) -> Result<String> {
    let registered = domain::operator(conn, cfg, &registration).await?;
    let origin = registered["origin"]
        .as_str()
        .ok_or("missing delegated origin")?;
    let cmd = Action::Trigger {
        id: origin.into(),
        key: key.into(),
        body: serde_json::json!({"text":goal}).to_string(),
    };
    let result = domain::operator(conn, cfg, &cmd).await?;
    Ok(result["execution"]
        .as_str()
        .ok_or("missing delegated execution")?
        .into())
}

pub enum Change {
    /// Tasks and night work of a store an upgrade filled run from now on.
    Opened,
    Operator(Action),
    Human(i64, i64),
    Defer(i64, i64),
    Wait(String, i64),
    Schedule(i64, i64),
    Watchdog(watchdog::Step),
    /// Her own timed wake: the person whose private route it runs in, and its slot.
    Wakeup(String, String),
    /// The turn, its soul file, its transcribed audio, and the files it looked at that changed since.
    Prepare(
        String,
        String,
        Option<audio::Unheard>,
        std::collections::HashMap<String, String>,
    ),
    Hold(String, String),
    /// The process stops by itself with requests of turns still out: nobody will read their answers.
    Cut,
    /// The process starts: Works another one left in the middle, without a word, wait a moment.
    Interrupted(i64),
    /// A paid send waits for its receiver: the turn sleeps until then, never held.
    Reconnect(String, i64),
}
pub async fn apply(conn: &mut SqliteConnection, cfg: &Config, action: &Change) -> Result<Value> {
    match action {
        Change::Opened => {
            crate::upgrade::opened(conn).await?;
            Ok(Value::Null)
        }
        Change::Wait(id, now) => Ok(serde_json::json!(
            crate::work::wait::reconcile(conn, id, *now).await?
        )),
        Change::Schedule(id, now) => {
            crate::work::schedule::due::reconcile(conn, cfg, *id, *now).await?;
            Ok(Value::Null)
        }
        Change::Watchdog(step) => watchdog::apply(conn, cfg, step).await,
        Change::Wakeup(person, slot) => wakeup::admit(conn, cfg, person, slot).await,
        Change::Operator(cmd) => {
            if matches!(cmd,Action::Register{id,..}|Action::Trigger{id,..} if id.starts_with("proactive:") || id.starts_with("wakeup:"))
            {
                return Err("reserved proactive origin".into());
            }
            domain::operator(conn, cfg, cmd).await
        }
        Change::Human(event, now) => {
            domain::admit_human(conn, cfg, *event, *now).await?;
            sqlx::query("DELETE FROM main_admission_delays WHERE event=?")
                .bind(event)
                .execute(conn)
                .await?;
            Ok(Value::Null)
        }
        Change::Defer(event, until) => {
            sqlx::query("INSERT INTO main_admission_delays(event,retry_after,failures) VALUES(?,?,1)
                ON CONFLICT(event) DO UPDATE SET retry_after=excluded.retry_after,failures=main_admission_delays.failures+1")
                .bind(event).bind(until).execute(conn).await?;
            Ok(Value::Null)
        }
        Change::Prepare(exec, soul, audio, changed) => {
            step::prepare(conn, cfg, exec, soul, audio.as_ref(), changed).await
        }
        Change::Cut => {
            crate::model::retry::cut(conn).await?;
            // What was between requests waits as a cut request does.
            crate::model::retry::interrupted(conn, now()?, crate::model::ended::CANCELLED).await?;
            Ok(Value::Null)
        }
        Change::Interrupted(now) => {
            crate::model::retry::interrupted(conn, *now, crate::model::retry::INTERRUPTED).await?;
            Ok(Value::Null)
        }
        Change::Hold(exec, reason) => step::stop(conn, exec, reason).await,
        Change::Reconnect(exec, until) => {
            sqlx::query("UPDATE main_turns SET ready_after=max(ready_after,?) WHERE execution=?")
                .bind(until)
                .bind(exec)
                .execute(conn)
                .await?;
            Ok(Value::Null)
        }
    }
}
async fn write(store: &Store, cfg: &Arc<Config>, change: Change) -> Result<Value> {
    store
        .write(Mutation::Main(cfg.clone(), Box::new(change)))
        .await
}
pub async fn invoke(store: &Store, action: Action) -> Result<Value> {
    let cfg = crate::model::profile_store::runtime::current(store)
        .await?
        .ok_or("Main not configured")?;
    if let Action::Inspect { execution } = action {
        let mut tx = store.readers().begin().await?;
        return domain::inspect(&mut tx, &execution).await;
    }
    write(store, &cfg, Change::Operator(action)).await
}
fn now() -> Result<i64> {
    Ok(i64::try_from(
        SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis(),
    )?)
}
/// Records, once the runner has stopped, which requests that stop cut: their Works ask again at the next start.
pub(crate) async fn cut(store: &Store) {
    if let Some(cfg) = store.main.clone()
        && write(store, &cfg, Change::Cut).await.is_err()
    {
        eprintln!("The requests this stop cut could not be recorded");
    }
}
pub fn start(
    store: Store,
    data: PathBuf,
    hub: crate::gateway::qq::Hub,
) -> Result<Option<tokio::task::JoinHandle<()>>> {
    let Some(cfg) = store.main.clone() else {
        return Ok(None);
    };
    cfg.validate()?;
    let client = crate::https::client()?
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .connect_timeout(crate::model::chain::CONNECT_TIMEOUT)
        .timeout(Duration::from_secs(30))
        .build()?;
    let runner = Runner {
        hub,
        store,
        cfg,
        client,
        data,
        active: HashMap::new(),
        opened: false,
        since: now()?,
        tasks: tokio::task::JoinSet::new(),
        schedules_last: None,
        wake_last: None,
    };
    Ok(Some(tokio::spawn(runner.serve())))
}

struct Job {
    entry: String,
    /// Whether it runs a subtask.
    child: bool,
    cancel: watch::Sender<bool>,
    task: tokio::task::Id,
}
struct Runner {
    hub: crate::gateway::qq::Hub,
    store: Store,
    cfg: Arc<Config>,
    client: reqwest::Client,
    data: PathBuf,
    active: HashMap<String, Job>,
    opened: bool,
    /// When this process began: before it starts any notice.
    since: i64,
    tasks: tokio::task::JoinSet<String>,
    schedules_last: Option<std::time::Instant>,
    /// The last slot of her own wake this process saw.
    wake_last: Option<String>,
}
/// The messages Main can admit now, the oldest first. Those behind a stop that has not been carried out are left out, so
/// that one conversation never fills what is read here.
pub(crate) const ADMISSIBLE: &str = "SELECT s.event_id FROM accepted_sources s JOIN events e ON e.id=s.event_id JOIN entries d ON d.id=e.entry_id
            JOIN assignments a ON a.id=e.actor_stage AND a.status='active' JOIN assignments b ON b.id=e.bot_stage AND b.status='active'
            JOIN persons p ON p.id=e.raw_actor JOIN persons r ON r.id=coalesce(p.current_root,p.id)
            WHERE p.enabled AND r.enabled AND d.closed_at IS NULL AND NOT EXISTS(SELECT 1 FROM main_inputs WHERE event=s.event_id)
            AND NOT EXISTS(SELECT 1 FROM compact_manual WHERE event=s.event_id) AND NOT EXISTS(SELECT 1 FROM work_explicit_answers WHERE event=s.event_id) AND NOT EXISTS(SELECT 1 FROM work_wait_routed WHERE event=s.event_id) AND NOT EXISTS(SELECT 1 FROM host_command_events WHERE event=s.event_id) AND NOT EXISTS(SELECT 1 FROM main_controls WHERE event=s.event_id) AND NOT EXISTS(SELECT 1 FROM limited_inputs WHERE event=s.event_id) AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=s.event_id)
            AND NOT EXISTS(SELECT 1 FROM executions x WHERE x.source=s.event_id AND (x.state!='pending' OR x.cancelled))
            AND NOT EXISTS(SELECT 1 FROM main_admission_delays WHERE event=s.event_id AND retry_after>?)
            AND NOT EXISTS(SELECT 1 FROM stops_waiting w WHERE w.entry=e.entry_id AND w.event<s.event_id) ORDER BY s.event_id LIMIT 64";

impl Runner {
    async fn serve(mut self) {
        let mut timer = tokio::time::interval(Duration::from_millis(50));
        timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        let mut last_error = None;
        loop {
            tokio::select! {
                Some(result)=self.tasks.join_next(),if !self.tasks.is_empty()=>match result{
                    Ok(exec)=>{self.active.remove(&exec);}
                    Err(error)=>{
                        let original=self.active.iter().find(|(_,job)|job.task==error.id()).map(|(exec,_)|exec.clone());
                        if let Some(exec)=original{
                            self.active.remove(&exec);
                            let _=write(&self.store,&self.cfg,Change::Hold(exec,"runner_interrupted".into())).await;
                        }
                    }
                },
                _=timer.tick()=>{
                    let started = std::time::Instant::now();
                    let failure=self.tick().await.err().map(|err|err.to_string());
                    self.store.active_turns.record("selection", started.elapsed(), failure.is_some());
                    if failure!=last_error && failure.is_some(){eprintln!("Main admission paused: {}",failure.as_deref().unwrap_or_default());}
                    last_error=failure;
                }
            }
        }
    }

    async fn settle_schedules(&mut self, timestamp: i64) -> Result<()> {
        let settings = &crate::settings::get().automation;
        if let Some(poll) = settings.poll {
            if self
                .schedules_last
                .is_some_and(|last| last.elapsed() < poll)
            {
                return Ok(());
            }
            self.schedules_last = Some(std::time::Instant::now());
        }
        for schedule in
            crate::work::schedule::due::ready(self.store.readers(), timestamp, settings.enabled)
                .await?
        {
            write(
                &self.store,
                &self.cfg,
                Change::Schedule(schedule, timestamp),
            )
            .await?;
            #[cfg(test)]
            crate::store::tests::commit_barrier("schedule-admitted").await;
        }
        Ok(())
    }

    async fn wake(&mut self, timestamp: i64) -> Result<()> {
        let slot = crate::settings::get().conversation.wake_slot(timestamp);
        let Some(slot) = slot.filter(|slot| self.wake_last.as_ref() != Some(slot)) else {
            return Ok(());
        };
        self.wake_last = Some(slot.clone());
        for person in wakeup::discover(self.store.readers(), &slot).await? {
            let change = Change::Wakeup(person, slot.clone());
            if write(&self.store, &self.cfg, change).await.is_err() {
                eprintln!("Timed wake admission failed");
            }
        }
        Ok(())
    }

    async fn resume_waits(&self, timestamp: i64) -> Result<()> {
        let waits:Vec<String>=sqlx::query_scalar("SELECT w.id FROM work_waits w JOIN work_nodes n ON n.id=w.work WHERE w.state='armed' AND n.goal IS NOT NULL ORDER BY w.rowid").fetch_all(self.store.readers()).await?;
        for wait in waits {
            let mut read = self.store.readers().begin().await?;
            let ready = crate::work::wait::ready(&mut read, &wait, timestamp).await?;
            drop(read);
            if ready {
                let _ = write(&self.store, &self.cfg, Change::Wait(wait, timestamp)).await;
            }
        }
        Ok(())
    }

    async fn tick(&mut self) -> Result<()> {
        self.cfg = crate::model::profile_store::runtime::current(&self.store)
            .await?
            .ok_or("Main not configured")?;
        let timestamp = now()?;
        if !self.opened {
            let first: bool = sqlx::query_scalar(crate::upgrade::UNOPENED)
                .fetch_one(self.store.readers())
                .await?;
            if first {
                write(&self.store, &self.cfg, Change::Opened).await?;
            }
            let left: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM proactive_turns WHERE state='running')",
            )
            .fetch_one(self.store.readers())
            .await?;
            if left {
                let lost = watchdog::Step::Lost(self.since, timestamp);
                write(&self.store, &self.cfg, Change::Watchdog(lost)).await?;
            }
            write(&self.store, &self.cfg, Change::Interrupted(timestamp)).await?;
            self.opened = true;
        }
        self.wake(timestamp).await?;
        let started = std::time::Instant::now();
        let schedules = self.settle_schedules(timestamp).await;
        self.store
            .active_turns
            .record("settle_schedules", started.elapsed(), schedules.is_err());
        schedules?;
        // Controls a crash or an offline connector left unwritten go out again under their keys.
        crate::work::delegation::kick(&self.store);
        let started = std::time::Instant::now();
        let waits = self.resume_waits(timestamp).await;
        self.store
            .active_turns
            .record("resume", started.elapsed(), waits.is_err());
        waits?;
        // Before anything said since is admitted, or starts in the session that is to end.
        crate::commands::wishes::settle(&self.store).await?;
        let events: Vec<i64> = sqlx::query_scalar(ADMISSIBLE)
            .bind(timestamp)
            .fetch_all(self.store.readers())
            .await?;
        for event in events {
            if write(&self.store, &self.cfg, Change::Human(event, timestamp))
                .await
                .is_err()
            {
                write(
                    &self.store,
                    &self.cfg,
                    Change::Defer(event, timestamp + 5000),
                )
                .await?;
            }
        }
        let mut busy: HashSet<String> = self.active.values().map(|job| job.entry.clone()).collect();
        for (exec, job) in &self.active {
            let cancelled: bool = sqlx::query_scalar("SELECT cancelled FROM executions WHERE id=?")
                .bind(exec)
                .fetch_one(self.store.readers())
                .await?;
            if cancelled && !*job.cancel.borrow() {
                let _ = job.cancel.send(true);
            }
        }
        let most = crate::settings::get()
            .tooling
            .subagent_runs
            .unwrap_or(usize::MAX);
        let mut children = self.active.values().filter(|job| job.child).count();
        let rows=sqlx::query(&format!("SELECT x.id,l.lane,x.source IS NOT NULL AS foreground,EXISTS(SELECT 1 FROM work_runs r JOIN work_nodes w ON w.id=r.work WHERE r.execution=x.id AND w.parent IS NOT NULL) AS child FROM executions x JOIN main_turns t ON t.execution=x.id JOIN main_work_lanes l ON l.execution=x.id WHERE x.state IN ('pending','running')
          AND NOT x.cancelled AND NOT EXISTS(SELECT 1 FROM work_held h WHERE h.work=x.work_id) AND t.ready_after<=?1 AND NOT (?2 AND child) AND NOT EXISTS(SELECT 1 FROM main_turns prior JOIN executions p ON p.id=prior.execution JOIN main_work_lanes pl ON pl.execution=p.id
          WHERE pl.lane=l.lane AND prior.rowid<t.rowid AND p.state IN ('pending','running') AND NOT p.cancelled AND NOT EXISTS(SELECT 1 FROM work_held h WHERE h.work=p.work_id)
            AND NOT EXISTS(SELECT 1 FROM work_yields y WHERE y.execution=p.id AND y.turn=x.id)
            AND NOT EXISTS(SELECT 1 FROM work_runs q JOIN work_nodes n ON n.id=q.work WHERE q.execution=p.id AND n.status='queued' AND prior.ready_after>?1))
          AND NOT EXISTS(SELECT 1 FROM work_yields y JOIN executions g ON g.id=y.turn JOIN main_turns gt ON gt.execution=g.id WHERE y.execution=x.id AND g.state IN('pending','running') AND NOT g.cancelled AND NOT EXISTS(SELECT 1 FROM work_held h WHERE h.work=g.work_id)
            AND NOT EXISTS(SELECT 1 FROM work_runs q JOIN work_nodes n ON n.id=q.work WHERE q.execution=g.id AND n.status='queued' AND gt.ready_after>?1)) AND t.conversation NOT IN({}) ORDER BY t.rowid LIMIT 32",crate::commands::wishes::OWED))
          .bind(timestamp).bind(children>=most).fetch_all(self.store.readers()).await?;
        for row in rows {
            let exec: String = row.try_get("id")?;
            let entry: String = row.try_get("lane")?;
            if self.active.len() >= 32 {
                break;
            }
            let child: bool = row.try_get("child")?;
            if child && children >= most {
                continue;
            }
            if !busy.insert(entry.clone()) {
                continue;
            }
            children += usize::from(child);
            let (tx, rx) = watch::channel(false);
            let (store, cfg, client, data) = (
                self.store.clone(),
                self.cfg.clone(),
                self.client.clone(),
                self.data.clone(),
            );
            let cfg = if let Some(profile)=sqlx::query_scalar::<_,String>("SELECT w.profile FROM work_runs r JOIN work_nodes w ON w.id=r.work WHERE r.execution=?1 UNION ALL SELECT profile FROM schedule_occurrences WHERE execution=?1 LIMIT 1").bind(&exec).fetch_optional(self.store.readers()).await?{
                Arc::new(serde_json::from_str(&profile)?)
            }else{cfg};
            let cfg = match crate::model::profile_store::runtime::original(&store, &exec, cfg).await
            {
                Ok(cfg) => cfg,
                Err(_) => {
                    write(
                        &store,
                        &self.cfg,
                        Change::Hold(exec, "original_profile_unavailable".into()),
                    )
                    .await?;
                    continue;
                }
            };
            let id = exec.clone();
            let foreground = row.try_get::<bool, _>("foreground")?;
            let hub = self.hub.clone();
            let scope = {
                let mut reader = store.readers().acquire().await?;
                crate::settings::stored::scope(&mut reader, &id).await?
            };
            let turn = async move {
                let _live = store.active_turns.enter(&id, foreground);
                if let Err(error) =
                    transport::run(&store, &cfg, &client, &data, &id, rx, &hub).await
                    // A paused Work keeps its run where it is: the resume goes on with it, so nothing it was
                    // told or answered is lost (upstream retires the worker's lease and keeps its checkpoint).
                    && !error.is::<crate::runtime::effects::Suspended>()
                {
                    let reason = if error.is::<crate::tools::registry::Retired>() {
                        "tool_contract_retired"
                    } else if error.is::<crate::social::model_receipt::SourceChanged>() {
                        crate::social::model_receipt::CHANGED
                    } else if crate::model::retry::busy(error.as_ref()) {
                        crate::work::failed::BUSY
                    } else {
                        "runner_failed"
                    };
                    let _ = write(&store, &cfg, Change::Hold(id.clone(), reason.into())).await;
                }
                id
            };
            let task = self
                .tasks
                .spawn(crate::settings::stored::within(scope, turn));
            self.active.insert(
                exec,
                Job {
                    entry,
                    child,
                    cancel: tx,
                    task: task.id(),
                },
            );
        }
        Ok(())
    }
}
