//! A route's frozen, ordered profile chain, and the physical exchange of one attempt on it.
//!
//! Fallback profiles are compiled into the head's binding, so the contract an execution
//! freezes covers its chain, and an empty chain serializes, and hashes, as before. A hop is
//! the purpose's own settings over the fallback's profile, checked as the purpose's own
//! route is, and it sends a body it builds from the logical request (`ask`).

use super::{
    ask::Ask,
    attempt::{self, Action, BudgetExhausted, Hop},
};
use crate::{
    Result,
    context::compact_public::{input_budget, wire::estimate},
    model::profile_store::runtime::project,
    runtime::main::Config,
    store::Store,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{borrow::Cow, future::Future, sync::LazyLock, time::Duration};

type Error = Box<dyn std::error::Error + Send + Sync>;

/// Bounds the connect phase only, before any request byte reaches the provider (oracle #697).
pub(crate) const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

pub(crate) enum Exchange {
    /// No request byte reached the provider: preparing the request or connecting failed.
    NotSent(&'static str, Error),
    /// The request may have reached the provider, and no answer came back.
    Unknown(Error),
    /// The provider answered; `complete` is false when the body was cut or overran the cap.
    Answer {
        status: u16,
        bytes: Vec<u8>,
        complete: bool,
        /// The body stopped because the profile's own time was over.
        late: bool,
        /// How long the provider asks its caller to wait, in seconds.
        retry_after: Option<f64>,
    },
}

/// The name of the variable a profile's key is read from.
fn variable(cfg: &Config) -> Option<String> {
    cfg.profile_binding.as_ref()?.profile["api_key_env"]
        .as_str()
        .map(str::to_owned)
}

/// The kind of failure behind a request nobody answered (oracle LLMTimeoutError, LLMUnavailableError).
fn failure(error: &Error) -> &'static str {
    if error
        .downcast_ref::<reqwest::Error>()
        .is_some_and(reqwest::Error::is_timeout)
    {
        "timeout"
    } else {
        "unavailable"
    }
}

static CALLS: LazyLock<Option<tokio::sync::Semaphore>> = LazyLock::new(|| {
    let most = crate::settings::get().limits.model_calls;
    most.map(tokio::sync::Semaphore::new)
});

/// One of the GLOBAL_LLM_CONCURRENCY calls a deployment makes at a time, held until the whole answer
/// is read. Whoever records an attempt takes its place first: one that is stopped while it waits has
/// recorded nothing, and a recorded attempt is one that was sent. The writer is never held meanwhile.
pub(crate) type Place = Option<tokio::sync::SemaphorePermit<'static>>;

pub(crate) async fn place() -> Place {
    match CALLS.as_ref() {
        Some(calls) => calls.acquire().await.ok(),
        None => None,
    }
}

/// Sends a request that no attempt records.
pub(crate) async fn send(client: &reqwest::Client, cfg: &Config, raw: &str) -> Exchange {
    send_in(&place().await, client, cfg, raw).await
}

/// Sends one physical attempt. Only a failure before the connection exists proves the
/// provider never saw the request; a failure after it may follow a paid acceptance.
pub(crate) async fn send_in(
    _place: &Place,
    client: &reqwest::Client,
    cfg: &Config,
    raw: &str,
) -> Exchange {
    // A profile may be loaded without its key; it fails here, unsent, so that a chain goes on.
    if cfg.credentials.as_ref().is_some_and(|held| held.missing) {
        return Exchange::NotSent(
            "credential_missing",
            "provider_credential_unavailable".into(),
        );
    }
    let client = match client_for(client, cfg) {
        Ok(client) => client,
        Err(error) => return Exchange::NotSent("not_sent", error),
    };
    let request = match prepare(&client, cfg, raw) {
        Ok(request) => request,
        Err(error) => return Exchange::NotSent("not_sent", error),
    };
    let mut response = match request.send().await {
        Ok(response) => response,
        Err(error) if error.is_connect() => {
            return Exchange::NotSent("connect_failed", error.into());
        }
        Err(error) if error.is_builder() => return Exchange::NotSent("not_sent", error.into()),
        Err(error) => return Exchange::Unknown(error.into()),
    };
    let status = response.status().as_u16();
    let retry_after = super::retry::asked(response.headers());
    let mut bytes = Vec::new();
    let mut late = false;
    let complete = loop {
        match response.chunk().await {
            Ok(Some(part)) if bytes.len() + part.len() <= 8 * 1024 * 1024 => bytes.extend(part),
            Ok(Some(part)) => {
                let remaining = 8 * 1024 * 1024 - bytes.len();
                bytes.extend_from_slice(&part[..remaining]);
                break false;
            }
            Ok(None) => break true,
            Err(error) => {
                late = error.is_timeout();
                break false;
            }
        }
    };
    let utf8 = std::str::from_utf8(&bytes).is_ok();
    Exchange::Answer {
        status,
        bytes,
        complete: complete && utf8,
        late,
        retry_after,
    }
}

fn timeout(cfg: &Config) -> Result<Option<Duration>> {
    cfg.profile_binding
        .as_ref()
        .map(|binding| {
            let seconds = binding.profile["timeout_seconds"]
                .as_f64()
                .ok_or("validation_error")?;
            Ok(Duration::try_from_secs_f64(seconds)?)
        })
        .transpose()
}

/// How long one profile may spend connecting: its own bound, else CONNECT_TIMEOUT, never past
/// its whole-request timeout (oracle #697). Dispatch, `model.test` and `model.discover` all
/// read it here.
pub(crate) fn connect_bound(cfg: &Config) -> Result<Duration> {
    let connect = cfg
        .profile_binding
        .as_ref()
        .and_then(|binding| binding.profile["connect_timeout_seconds"].as_f64())
        .map(Duration::try_from_secs_f64)
        .transpose()?
        .unwrap_or(CONNECT_TIMEOUT);
    Ok(connect.min(timeout(cfg)?.unwrap_or(Duration::MAX)))
}

/// The caller's shared client, which connects within CONNECT_TIMEOUT, or for another bound
/// a client of its own. Every model call honours the system proxy, as upstream's do.
pub(crate) fn client_for<'a>(
    client: &'a reqwest::Client,
    cfg: &Config,
) -> Result<Cow<'a, reqwest::Client>> {
    let connect = connect_bound(cfg)?;
    if connect == CONNECT_TIMEOUT {
        return Ok(Cow::Borrowed(client));
    }
    Ok(Cow::Owned(
        reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .connect_timeout(connect)
            .build()?,
    ))
}

/// The profile as this one request is sent with: its own connection, and whose request it is told
/// apart from the prompt (oracle JSONHTTPProvider._prepare).
pub(crate) fn in_session(cfg: &Config, session: Option<&str>) -> Config {
    let mut cfg = cfg.clone();
    if let (Some(session), Some(held)) = (session, &cfg.credentials) {
        let mut held = held.as_ref().clone();
        held.headers
            .retain(|name, _| !name.eq_ignore_ascii_case("x-session-id"));
        held.headers.insert("x-session-id".into(), session.into());
        cfg.credentials = Some(std::sync::Arc::new(held));
    }
    cfg
}

fn prepare(client: &reqwest::Client, cfg: &Config, raw: &str) -> Result<reqwest::RequestBuilder> {
    let mut request = client
        .post(&cfg.endpoint)
        .header("Content-Type", "application/json")
        .body(raw.to_owned());
    if cfg.protocol.is_messages() {
        request = request.header("anthropic-version", "2023-06-01");
    }
    let secret = if cfg.profile_binding.is_some() {
        let credentials = cfg
            .credentials
            .as_ref()
            .ok_or("original_provider_credential_unavailable")?;
        for (name, value) in &credentials.headers {
            request = request.header(name, value);
        }
        if let Some(timeout) = timeout(cfg)? {
            request = request.timeout(timeout);
        }
        credentials.key.clone()
    } else {
        cfg.key_env
            .as_ref()
            .map(|key| std::env::var(key).map_err(|_| "provider credential unavailable"))
            .transpose()?
    };
    if let Some(secret) = secret {
        request = if cfg.protocol.is_messages() {
            request.header("x-api-key", secret)
        } else if cfg.protocol.is_gemini() {
            request.header("x-goog-api-key", secret)
        } else {
            request.bearer_auth(secret)
        };
    }
    Ok(request)
}

/// Whether the route has any fallback to walk to.
pub(crate) fn chained(head: &Config) -> bool {
    !fallbacks(head).is_empty()
}

fn fallbacks(head: &Config) -> &[Config] {
    head.profile_binding
        .as_ref()
        .map_or(&[], |binding| binding.fallbacks.as_slice())
}

/// The configuration that sends hop `index`: the purpose's own settings (network permission,
/// budgets, tool policy) over the fallback's profile, validated as the purpose's own route is.
pub(crate) fn hop(head: &Config, index: usize) -> Result<Config> {
    let Some(position) = index.checked_sub(1) else {
        return Ok(head.clone());
    };
    let fallback = fallbacks(head)
        .get(position)
        .ok_or("original fallback hop unavailable")?;
    project(head, fallback)
}

/// Hop `index` as a request that carries its provider state is sent and read there: its own
/// wire with the head's native search need, which is how the walked request that began that
/// state was built (`Ask::hop`).
pub(crate) fn carried(head: &Config, index: usize) -> Result<Config> {
    let mut cfg = hop(head, index)?;
    cfg.native_web_search = head.native_web_search;
    if !cfg.native_web_search {
        cfg.gemini_mixed_tools = false;
    }
    Ok(cfg)
}

/// What an attempt records about the profile hop `index` is sent with, read from the
/// purpose's own frozen contract.
pub(crate) fn route(head: &Config, index: usize) -> Result<Hop> {
    let profile = match index.checked_sub(1) {
        None => head,
        Some(position) => fallbacks(head)
            .get(position)
            .ok_or("original fallback hop unavailable")?,
    };
    let binding = profile.profile_binding.as_ref();
    Ok(Hop {
        index: i64::try_from(index)?,
        profile_id: binding.map(|binding| binding.id.clone()),
        provider: binding
            .and_then(|binding| binding.profile["provider"].as_str().map(str::to_owned)),
        model: profile.model.clone(),
        revision: profile.contract(),
        request: None,
        output: None,
        resend: 0,
    })
}

/// Whether a body declares provider-native tools, which only a profile with them can carry.
pub(crate) fn native_tools(body: &Value) -> bool {
    body["tools"].as_array().is_some_and(|items| {
        items.iter().any(|t| {
            t["googleSearch"].is_object()
                || matches!(
                    t["type"].as_str(),
                    Some("web_search" | "web_search_20250305")
                )
        })
    })
}

/// What a walk's caller decides: what it sets on a body after building it for a profile,
/// and what an incomplete answer is recorded as.
pub(crate) struct Caller<'a> {
    /// A request whose bytes belong to no model protocol (a JEV route) never falls back.
    pub fixed: bool,
    pub finish: fn(&Config, &mut Value),
    pub incomplete: &'a str,
}

pub(crate) fn finished(_: &Config, _: &mut Value) {}

/// Why a hop does not take a request. Past the head a refusal skips the hop; at the head it is
/// the request's local error, and nothing is reserved or sent (oracle executor).
#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) enum Refusal {
    Unreachable,
    Capability,
    Capacity,
}

impl Refusal {
    pub(crate) fn diagnostic(self) -> &'static str {
        match self {
            Self::Unreachable => "model_route_unreachable",
            Self::Capability => "model_capability_unavailable",
            Self::Capacity => "model_request_capacity",
        }
    }
}

/// The one rule every dispatch of a chained route passes, the head included: the hop declares
/// what the logical request asks of it, and the body it sends fits the hop's own input limit.
/// `cfg` is the hop's profile; a body that carries provider state has no logical request.
pub(crate) fn admit(
    cfg: &Config,
    ask: Option<&Ask>,
    body: &Value,
) -> std::result::Result<(), Refusal> {
    if ask.is_some_and(|ask| !ask.admits(cfg)) {
        return Err(Refusal::Capability);
    }
    let sending = ask.map_or_else(|| Cow::Borrowed(cfg), |ask| Cow::Owned(ask.hop(cfg)));
    let output = u64::try_from(sending.max_output).map_err(|_| Refusal::Capacity)?;
    let limit = input_budget(sending.max_input_tokens, sending.context_window, output);
    if limit.is_some_and(|limit| estimate(&sending, body) > limit) {
        return Err(Refusal::Capacity);
    }
    Ok(())
}

/// Hop `index`'s profile and the body it sends for the logical request, if it admits it.
fn build(
    head: &Config,
    index: usize,
    ask: &Ask,
    finish: fn(&Config, &mut Value),
) -> std::result::Result<(Config, Value), Refusal> {
    let cfg = hop(head, index).map_err(|_| Refusal::Unreachable)?;
    let sending = ask.hop(&cfg);
    // An encoder that cannot express the request is a capability the hop lacks.
    let mut body = ask.encode(&sending).map_err(|_| Refusal::Capability)?;
    finish(&sending, &mut body);
    admit(&cfg, Some(ask), &body)?;
    Ok((sending, body))
}

/// A hop passed over, and why, in the oracle's words.
#[derive(Serialize, Deserialize)]
pub(crate) struct Skipped {
    pub hop: i64,
    pub profile_id: Option<String>,
    pub outcome: String,
}

/// Where a walk goes next: the first hop that admits the request, if any, and those before it that
/// do not. A hop passed over is neither reserved nor sent (oracle executor: capability and capacity
/// refusals skip the hop).
pub(crate) struct Onward {
    pub hop: Option<(Hop, Config)>,
    pub skipped: Vec<Skipped>,
}

impl Onward {
    /// What records the hops passed over, if there are any.
    pub(crate) fn record(&self, logical: &str) -> Result<Option<Action>> {
        if self.skipped.is_empty() {
            return Ok(None);
        }
        Ok(Some(Action::Skip {
            logical: logical.into(),
            hops: serde_json::to_string(&self.skipped)?,
        }))
    }
}

pub(crate) fn next(
    head: &Config,
    after: usize,
    ask: &Ask,
    finish: fn(&Config, &mut Value),
) -> Result<Onward> {
    let mut skipped = Vec::new();
    for index in after + 1..=fallbacks(head).len() {
        let mut hop = route(head, index)?;
        let (cfg, body) = match build(head, index, ask, finish) {
            Ok(built) => built,
            Err(refusal) => {
                let outcome = match refusal {
                    Refusal::Capacity => "skipped_capacity",
                    Refusal::Capability | Refusal::Unreachable => "skipped_capability",
                };
                skipped.push(Skipped {
                    hop: hop.index,
                    profile_id: hop.profile_id,
                    outcome: outcome.into(),
                });
                continue;
            }
        };
        hop.request = Some(body.to_string());
        hop.output = Some(cfg.max_output);
        return Ok(Onward {
            hop: Some((hop, cfg)),
            skipped,
        });
    }
    Ok(Onward { hop: None, skipped })
}

/// The head's body for a logical request, under the rule every later hop passes. A route
/// without fallbacks sends its head as it did before the chain, unjudged.
pub(crate) fn first(
    head: &Config,
    ask: &Ask,
    finish: fn(&Config, &mut Value),
) -> Result<std::result::Result<(Value, Config), Refusal>> {
    if !chained(head) {
        let cfg = ask.hop(head);
        let mut body = ask.encode(&cfg)?;
        finish(&cfg, &mut body);
        return Ok(Ok((body, cfg)));
    }
    Ok(build(head, 0, ask, finish).map(|(cfg, body)| (body, cfg)))
}

/// The logical request a reservation keeps for its fallbacks: none when the route has none,
/// so a route without fallbacks stores what it stored before the chain.
pub(crate) fn keep(head: &Config, ask: &Ask) -> Result<Option<String>> {
    if fallbacks(head).is_empty() {
        return Ok(None);
    }
    Ok(Some(serde_json::to_string(ask)?))
}

/// Between sends a definite budget exhaustion ends the chain on the refusal already recorded, and so
/// does a compaction that was withdrawn meanwhile; any other failure keeps its type and reaches the caller.
fn advance(granted: Result<Value>) -> Result<Option<Value>> {
    match granted {
        Ok(granted) if granted["dispatch_now"] == true => Ok(Some(granted)),
        Ok(_) => Ok(None),
        Err(error)
            if error.is::<BudgetExhausted>()
                || error.is::<crate::context::compact_public::job::Withdrawn>() =>
        {
            Ok(None)
        }
        Err(error) => Err(error),
    }
}

/// An attempt that got a complete answer with a status below 400, for the caller to judge.
pub(crate) struct Answer {
    pub attempt: String,
    pub cfg: Config,
    pub request: String,
    pub status: u16,
    pub bytes: Vec<u8>,
}

pub(crate) enum Walk {
    Answer(Box<Answer>),
    /// Every attempt is recorded, and none left an answer to judge.
    Settled,
    /// The caller interrupted a send; that attempt is recorded unknown.
    Interrupted,
}

/// How often a profile takes the same bytes again after a refusal of the transport's kind. One
/// physical request is all a provider-native tool gets, for it leaves no local receipt.
fn resends(cfg: &Config, raw: &str) -> u64 {
    let most = cfg
        .profile_binding
        .as_ref()
        .and_then(|binding| binding.profile["max_retries"].as_u64())
        .unwrap_or(0);
    if most > 0 && serde_json::from_str::<Value>(raw).is_ok_and(|body| native_tools(&body)) {
        return 0;
    }
    most
}

/// The oracle's wait before resend `n`: random, up to a quarter second doubling to two.
async fn pause(n: u64) {
    let most = (250_u64 << n.saturating_sub(1).min(3)).min(2000);
    let wait = getrandom::u32().map_or(most, |random| u64::from(random) % (most + 1));
    tokio::time::sleep(Duration::from_millis(wait)).await;
}

/// Sends one logical request from its granted first permit along the head's frozen chain.
/// A profile first gets its own bounded resends of a request the transport refused.
/// It records every attempt that ends without an answer to judge, and moves on only past a
/// refusal that proves the provider never accepted the request, and only for a request whose
/// reservation kept the logical request its hops are built from: one that carries a hop's
/// provider state keeps none and stays on that hop.
pub(crate) async fn walk<D, DF, S, SF>(
    store: &Store,
    head: &Config,
    mut permit: Value,
    caller: Caller<'_>,
    mut dispatch: D,
    mut send: S,
    usage: impl Fn(&Config, &str) -> Value,
) -> Result<Walk>
where
    D: FnMut(Hop) -> DF,
    DF: Future<Output = Result<Value>>,
    S: FnMut(Config, String, Value) -> SF,
    SF: Future<Output = Option<Exchange>>,
{
    let mut index = usize::try_from(permit["hop"].as_i64().ok_or("missing hop")?)?;
    let ask: Option<Ask> = if caller.fixed || !permit["continuation"].is_null() {
        None
    } else {
        permit["ask"]
            .as_str()
            .map(serde_json::from_str)
            .transpose()?
    };
    let mut cfg = match &ask {
        Some(ask) => ask.hop(&hop(head, index)?),
        None => carried(head, index)?,
    };
    let mut resent = 0;
    loop {
        let attempt = permit["attempt"]
            .as_str()
            .ok_or("missing physical attempt")?
            .to_owned();
        let raw = permit["request_raw"]
            .as_str()
            .ok_or("missing paid request bytes")?
            .to_owned();
        // Each send is handed the permit its own hop was granted (a foreground generation is
        // per grant).
        let addressed = in_session(&cfg, permit["session"].as_str());
        let Some(exchange) = send(addressed, raw.clone(), permit.clone()).await else {
            let diagnostic = Some("interrupted".into());
            attempt::invoke(
                store,
                Action::Unknown {
                    attempt,
                    diagnostic,
                },
            )
            .await?;
            return Ok(Walk::Interrupted);
        };
        let receipt = match exchange {
            Exchange::NotSent(refusal, error) => {
                // The operator who inspects the request reads which variable is missing; no chat is told.
                let diagnostic = match refusal {
                    "credential_missing" => variable(&cfg),
                    "connect_failed" if failure(&error) == "timeout" => {
                        Some("connect_timeout".to_owned())
                    }
                    _ => None,
                };
                attempt::invoke(
                    store,
                    Action::NotSent {
                        attempt,
                        refusal: refusal.into(),
                        diagnostic,
                    },
                )
                .await?
            }
            Exchange::Unknown(error) => {
                let diagnostic = Some(failure(&error).into());
                attempt::invoke(
                    store,
                    Action::Unknown {
                        attempt,
                        diagnostic,
                    },
                )
                .await?;
                return Ok(Walk::Settled);
            }
            Exchange::Answer {
                status,
                bytes,
                complete,
                late,
                retry_after,
            } => {
                let body = String::from_utf8_lossy(&bytes).into_owned();
                let usage = usage(&cfg, &body).to_string();
                if !complete {
                    attempt::invoke(
                        store,
                        Action::Hold {
                            attempt,
                            body,
                            usage,
                            partial_bytes: Some(bytes),
                            diagnostic: if late { "timeout" } else { caller.incomplete }.into(),
                            unknown: true,
                            status: status.into(),
                        },
                    )
                    .await?;
                    return Ok(Walk::Settled);
                }
                if !(400..600).contains(&status) {
                    return Ok(Walk::Answer(Box::new(Answer {
                        attempt,
                        cfg,
                        request: raw,
                        status,
                        bytes,
                    })));
                }
                attempt::invoke(
                    store,
                    Action::Rejected {
                        attempt,
                        status: status.into(),
                        unbilled_before_model: false,
                        body,
                        usage,
                        retry_after,
                    },
                )
                .await?
            }
        };
        if receipt["not_accepted"] != true {
            return Ok(Walk::Settled);
        }
        if resent < resends(&cfg, &raw)
            && receipt["refusal"].as_str().is_some_and(attempt::resendable)
        {
            resent += 1;
            pause(resent).await;
            let mut again = route(head, index)?;
            again.request = Some(raw);
            again.output = Some(cfg.max_output);
            again.resend = resent;
            let Some(granted) = advance(dispatch(again).await)? else {
                return Ok(Walk::Settled);
            };
            permit = granted;
            continue;
        }
        let Some(ask) = ask.as_ref() else {
            return Ok(Walk::Settled);
        };
        let onward = next(head, index, ask, caller.finish)?;
        let logical = permit["logical"]
            .as_str()
            .ok_or("missing logical request")?;
        if let Some(record) = onward.record(logical)? {
            attempt::invoke(store, record).await?;
        }
        let Some((hop, next_cfg)) = onward.hop else {
            return Ok(Walk::Settled);
        };
        let next_index = usize::try_from(hop.index)?;
        let Some(granted) = advance(dispatch(hop).await)? else {
            return Ok(Walk::Settled);
        };
        permit = granted;
        index = next_index;
        cfg = next_cfg;
        resent = 0;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::host::maintenance::ReflectionDeferred;
    use serde_json::json;

    fn profile(id: &str, endpoint: &str, allow_remote: bool, fallbacks: Vec<Value>) -> Value {
        json!({"endpoint":endpoint,"model":format!("{id}-model"),"name":"Yuki","merge_ms":0,"root_slots":4,
            "max_input_units":10000,"max_output":100,"allow_remote":allow_remote,"key_env":null,"binding_endpoint":null,
            "profile_binding":{"id":id,"credential_hash":id,"fallbacks":fallbacks,
                "profile":{"id":id,"provider":"fixture","default_max_output_tokens":100,"timeout_seconds":10.0}}})
    }

    #[test]
    fn a_fallback_the_purpose_may_not_reach_is_no_hop() {
        let remote = profile(
            "remote",
            "https://models.invalid/v1/chat/completions",
            true,
            vec![],
        );
        let local = profile(
            "local",
            "http://127.0.0.1:9/v1/chat/completions",
            false,
            vec![],
        );
        let head: Config = serde_json::from_value(profile(
            "head",
            "http://127.0.0.1:8/v1/chat/completions",
            false,
            vec![remote, local],
        ))
        .unwrap();
        assert!(hop(&head, 1).is_err());
        assert_eq!(
            hop(&head, 2).unwrap().endpoint,
            "http://127.0.0.1:9/v1/chat/completions"
        );
        let mut main = head.clone();
        main.allow_remote = true;
        assert!(hop(&main, 1).is_ok());
    }

    #[test]
    fn the_head_of_a_chain_passes_the_rule_every_fallback_passes() {
        use crate::model::chat::{Mode, Task};
        let backup = profile(
            "backup",
            "http://127.0.0.1:9/v1/chat/completions",
            false,
            vec![],
        );
        let head = |capabilities: Value, max_input: Option<u64>, fallbacks: Vec<Value>| {
            let mut head = profile(
                "head",
                "http://127.0.0.1:8/v1/chat/completions",
                false,
                fallbacks,
            );
            head["profile_binding"]["profile"]["capabilities"] = capabilities;
            head["max_input_tokens"] = json!(max_input);
            serde_json::from_value::<Config>(head).unwrap()
        };
        let ask = |text: String, task: Option<Task>| Ask {
            layout: json!({"stream":false,"messages":[{"role":"user","content":text}]}),
            task,
            native: false,
            media: vec![],
        };
        let long = || "x".repeat(4000);
        let chained = head(json!(["tools"]), Some(50), vec![backup.clone()]);
        // A body past the head's own input limit is the head's local error, and it is never sent.
        assert_eq!(
            first(&chained, &ask(long(), None), finished).unwrap().err(),
            Some(Refusal::Capacity)
        );
        // So is a Task mode the head does not declare.
        let schema = Task {
            mode: Mode::JsonSchema,
            schema: json!({"type":"object"}),
            validation_retries: 0,
        };
        let roomy = head(json!(["tools"]), None, vec![backup]);
        assert_eq!(
            first(&roomy, &ask("x".into(), Some(schema)), finished)
                .unwrap()
                .err(),
            Some(Refusal::Capability)
        );
        // An admitted head sends the body its own encoder built.
        let (body, cfg) = first(&roomy, &ask("x".into(), None), finished)
            .unwrap()
            .unwrap();
        assert_eq!(
            (body["model"].as_str(), cfg.model.as_str()),
            (Some("head-model"), "head-model")
        );
        // A route without fallbacks sends its head as it did before the chain.
        let alone = head(json!([]), Some(50), vec![]);
        let (body, _) = first(&alone, &ask(long(), None), finished)
            .unwrap()
            .unwrap();
        assert_eq!(body["model"], "head-model");
    }

    #[tokio::test]
    async fn each_send_is_handed_the_permit_its_own_hop_was_granted() {
        use crate::model::attempt::Reservation;
        use sqlx::Connection;
        let data = std::env::temp_dir().join(format!("yuki-chain-walk-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&data);
        std::fs::create_dir_all(&data).unwrap();
        crate::store::bootstrap(&data).await.unwrap();
        {
            let options =
                sqlx::sqlite::SqliteConnectOptions::new().filename(data.join("core.sqlite"));
            let mut conn = sqlx::SqliteConnection::connect_with(&options)
                .await
                .unwrap();
            sqlx::raw_sql(
                "INSERT INTO entries(id,scope,space) VALUES('walk','group','[\"qq\",\"walk\",\"1\"]');
                 INSERT INTO main_origins(ref,kind,conversation) VALUES('embedding:walk','embedding','walk');
                 INSERT INTO executions(id,origin,state) VALUES('walk','embedding:walk','running');",
            )
            .execute(&mut conn)
            .await
            .unwrap();
            conn.close().await.unwrap();
        }
        let owner = crate::config::Owner::acquire(&data).unwrap();
        let store = Store::open(&owner).await.unwrap();
        let head: Config = serde_json::from_value(profile(
            "head",
            "http://127.0.0.1:8/v1/chat/completions",
            false,
            vec![profile(
                "backup",
                "http://127.0.0.1:9/v1/chat/completions",
                false,
                vec![],
            )],
        ))
        .unwrap();
        let ask = Ask {
            layout: json!({"stream":false,"messages":[{"role":"user","content":"reflect"}]}),
            task: None,
            native: false,
            media: vec![],
        };
        let (body, _) = first(&head, &ask, finished).unwrap().unwrap();
        for action in [
            Action::Root {
                execution: "walk".into(),
                slots: 4,
                units: 100_000,
            },
            Action::Activate {
                execution: "walk".into(),
                id: "walk-activation".into(),
                profile: head.contract(),
            },
            Action::Reserve(Reservation {
                activation: "walk-activation".into(),
                logical: "walk-logical".into(),
                input: 10,
                output: 100,
                safe_rate_limit_once: false,
                native_tools: false,
                request: body.to_string(),
                kind: None,
                chain: None,
                task: None,
                continuation: None,
                ask: keep(&head, &ask).unwrap(),
            }),
        ] {
            attempt::invoke(&store, action).await.unwrap();
        }
        let grant = |index: usize, hop: Hop, generation: u64| {
            let store = store.clone();
            async move {
                let mut permit = attempt::invoke(
                    &store,
                    Action::Dispatch {
                        logical: "walk-logical".into(),
                        attempt: format!("walk-logical:{index}"),
                        next: Some(hop),
                    },
                )
                .await?;
                permit["foreground_generation"] = json!(generation);
                Ok::<_, Error>(permit)
            }
        };
        // The foreground came and went between the hops: the fallback was granted later.
        let permit = grant(0, route(&head, 0).unwrap(), 3).await.unwrap();
        let seen = std::sync::Mutex::new(Vec::new());
        let walked = walk(
            &store,
            &head,
            permit,
            Caller {
                fixed: false,
                finish: finished,
                incomplete: "walk_incomplete",
            },
            |hop| grant(usize::try_from(hop.index).unwrap(), hop, 7),
            |_, _, permit| {
                let mut seen = seen.lock().unwrap();
                seen.push((
                    permit["attempt"].as_str().unwrap().to_owned(),
                    permit["foreground_generation"].as_u64(),
                ));
                let (status, bytes) = if seen.len() == 1 {
                    (503, br#"{"error":{"type":"server_error"}}"#.to_vec())
                } else {
                    (200, b"{}".to_vec())
                };
                async move {
                    Some(Exchange::Answer {
                        status,
                        bytes,
                        complete: true,
                        late: false,
                        retry_after: None,
                    })
                }
            },
            |_, _| Value::Null,
        )
        .await
        .unwrap();
        assert!(matches!(walked, Walk::Answer(_)));
        assert_eq!(
            seen.into_inner().unwrap(),
            [
                ("walk-logical:0".to_owned(), Some(3)),
                ("walk-logical:1".to_owned(), Some(7))
            ]
        );
        store.shutdown().await.unwrap();
        let _ = std::fs::remove_dir_all(&data);
    }

    #[test]
    fn only_an_exhausted_budget_or_a_withdrawal_between_sends_settles_on_the_earlier_refusal() {
        assert!(matches!(
            advance(Err(Box::new(
                crate::context::compact_public::job::Withdrawn
            ))),
            Ok(None)
        ));
        assert!(matches!(
            advance(Err(Box::new(BudgetExhausted("root budget exhausted")))),
            Ok(None)
        ));
        assert!(matches!(
            advance(Ok(json!({"dispatch_now":false}))),
            Ok(None)
        ));
        assert!(matches!(
            advance(Ok(json!({"dispatch_now":true}))),
            Ok(Some(_))
        ));
        let deferred = advance(Err(Box::new(ReflectionDeferred)));
        assert!(deferred.is_err_and(|e| e.is::<ReflectionDeferred>()));
        assert!(advance(Err("database is locked".into())).is_err());
    }
}
