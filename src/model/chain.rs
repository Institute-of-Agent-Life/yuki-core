//! A route's frozen, ordered profile chain, and the physical exchange of one attempt on it.
//!
//! Fallback profiles are compiled into the head's binding, so the contract an execution
//! freezes covers its chain, and an empty chain serializes, and hashes, as before. A hop is
//! the purpose's own settings over the fallback's profile, checked as the purpose's own
//! route is, and it sends a body built for that profile.

use super::{
    attempt::{self, Action, BudgetExhausted, Hop},
    chat::Task,
    wire::Protocol,
};
use crate::{
    Result,
    context::compact_public::{input_budget, wire::estimate},
    model::profile_store::{runtime::project, wire::configure},
    runtime::main::Config,
    store::Store,
};
use serde_json::{Value, json};
use std::{borrow::Cow, future::Future, time::Duration};

type Error = Box<dyn std::error::Error + Send + Sync>;

/// Bounds the connect phase only, before any request byte reaches the provider (oracle #697).
pub(crate) const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);

/// Whether a caller's shared client goes through the system proxy. A client built for
/// another connect bound keeps the caller's policy.
#[derive(Clone, Copy)]
pub(crate) enum Proxy {
    /// Main, auxiliary calls and extraction never use a proxy.
    Direct,
    /// Independent search and the Admin probe honour the system proxy.
    System,
}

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
    },
}

/// Sends one physical attempt. Only a failure before the connection exists proves the
/// provider never saw the request; a failure after it may follow a paid acceptance.
pub(crate) async fn send(
    client: &reqwest::Client,
    proxy: Proxy,
    cfg: &Config,
    raw: &str,
) -> Exchange {
    let client = match client_for(client, proxy, cfg) {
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
    let mut bytes = Vec::new();
    let complete = loop {
        match response.chunk().await {
            Ok(Some(part)) if bytes.len() + part.len() <= 8 * 1024 * 1024 => bytes.extend(part),
            Ok(Some(part)) => {
                let remaining = 8 * 1024 * 1024 - bytes.len();
                bytes.extend_from_slice(&part[..remaining]);
                break false;
            }
            Ok(None) => break true,
            _ => break false,
        }
    };
    let utf8 = std::str::from_utf8(&bytes).is_ok();
    Exchange::Answer {
        status,
        bytes,
        complete: complete && utf8,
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
/// a client of its own with the caller's proxy policy.
pub(crate) fn client_for<'a>(
    client: &'a reqwest::Client,
    proxy: Proxy,
    cfg: &Config,
) -> Result<Cow<'a, reqwest::Client>> {
    let connect = connect_bound(cfg)?;
    if connect == CONNECT_TIMEOUT {
        return Ok(Cow::Borrowed(client));
    }
    let builder = match proxy {
        Proxy::Direct => reqwest::Client::builder().no_proxy(),
        Proxy::System => reqwest::Client::builder(),
    };
    Ok(Cow::Owned(
        builder
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .connect_timeout(connect)
            .build()?,
    ))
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

/// Whether a request carries provider state a hop gave it, which only that hop reads back:
/// every non-Chat continuation does, and a Chat one whose assistant turns keep reasoning or
/// structured content.
pub(crate) fn carries_state(protocol: Protocol, body: &Value) -> bool {
    if !protocol.is_chat() {
        return true;
    }
    body["messages"].as_array().is_some_and(|messages| {
        messages.iter().any(|m| {
            m["role"] == "assistant"
                && (m["content"].is_array()
                    || [
                        "reasoning_details",
                        "reasoning",
                        "reasoning_content",
                        "encrypted_content",
                    ]
                    .iter()
                    .any(|field| !m[*field].is_null()))
        })
    })
}

/// Whether a body sends an image, which only a profile with image input can take.
fn sends_images(body: &Value) -> bool {
    match body {
        Value::Array(items) => items.iter().any(sends_images),
        Value::Object(fields) => {
            matches!(
                fields.get("type").and_then(Value::as_str),
                Some("image_url" | "input_image" | "image")
            ) || fields.contains_key("inlineData")
                || fields.contains_key("fileData")
                || fields.values().any(sends_images)
        }
        _ => false,
    }
}

/// The fields `wire::configure` derives from a Chat profile, and the token field it renames.
const CHAT_PROFILE_FIELDS: [&str; 9] = [
    "temperature",
    "reasoning_effort",
    "thinking",
    "enable_thinking",
    "thinking_budget",
    "reasoning",
    "reasoning_split",
    "reasoning_format",
    "include_reasoning",
];

/// A Chat body without what its profile added: the layout every protocol builds from.
fn chat_layout(body: &Value) -> Result<Value> {
    let mut layout = body.clone();
    let object = layout.as_object_mut().ok_or("validation_error")?;
    if let Some(limit) = object.remove("max_completion_tokens") {
        object.insert("max_tokens".into(), limit);
    }
    for field in CHAT_PROFILE_FIELDS {
        object.remove(field);
    }
    Ok(layout)
}

/// What a Messages profile sends as `thinking` and as its effort.
fn messages_thinking(cfg: &Config) -> (Option<Value>, Option<&String>) {
    if let Some(budget) = cfg.thinking_budget {
        (Some(json!({"type":"enabled","budget_tokens":budget})), None)
    } else if cfg.messages_thinking || cfg.reasoning_effort.is_some() {
        (
            Some(json!({"type":"adaptive"})),
            cfg.reasoning_effort.as_ref(),
        )
    } else {
        (None, None)
    }
}

/// The same request on another profile of the same protocol: the conversation stays as it is,
/// and only what each profile sets for itself changes.
fn retarget(from: &Config, to: &Config, body: &Value) -> Result<Value> {
    if to.protocol.is_chat() {
        let mut out = chat_layout(body)?;
        out["model"] = json!(to.model);
        out["max_tokens"] = json!(to.max_output);
        configure(to, &mut out)?;
        return Ok(out);
    }
    let mut out = body.clone();
    if to.protocol.is_gemini() {
        let generation = out["generationConfig"]
            .as_object_mut()
            .ok_or("validation_error")?;
        generation.remove("thinkingConfig");
        generation.remove("temperature");
        generation.insert("maxOutputTokens".into(), json!(to.max_output));
        if let Some(effort) = &to.reasoning_effort {
            generation.insert("thinkingConfig".into(), json!({"thinkingLevel":effort}));
        }
        configure(to, &mut out)?;
        return Ok(out);
    }
    out["model"] = json!(to.model);
    if to.protocol.is_messages() {
        let (thinking, effort) = messages_thinking(to);
        // Thinking decides the tool choice a Messages body was built with.
        if thinking.is_some() != messages_thinking(from).0.is_some() {
            return Err("fallback thinks differently from the request".into());
        }
        out["max_tokens"] = json!(to.max_output);
        let object = out.as_object_mut().ok_or("validation_error")?;
        match thinking {
            Some(thinking) => object.insert("thinking".into(), thinking),
            None => object.remove("thinking"),
        };
        let config = object
            .entry("output_config")
            .or_insert_with(|| json!({}))
            .as_object_mut()
            .ok_or("validation_error")?;
        match effort {
            Some(effort) => config.insert("effort".into(), json!(effort)),
            None => config.remove("effort"),
        };
        if config.is_empty() {
            object.remove("output_config");
        }
        return Ok(out);
    }
    out["max_output_tokens"] = json!(to.max_output);
    let object = out.as_object_mut().ok_or("validation_error")?;
    match &to.reasoning_effort {
        Some(effort) => object.insert("reasoning".into(), json!({"effort":effort})),
        None => object.remove("reasoning"),
    };
    Ok(out)
}

/// The body that sends a request built for `from` with `to` instead. Within one protocol only
/// each profile's own fields change; a Chat request is rebuilt in another protocol from its
/// layout. Content `to` cannot carry is an error, and `to` is then not sent.
pub(crate) fn shape(
    from: &Config,
    to: &Config,
    body: &Value,
    task: Option<&Task>,
) -> Result<Value> {
    // Native tools belong to the request: a profile without them cannot take it, and a
    // profile with them adds none the request did not have.
    let native = native_tools(body);
    if native && !to.native_web_search || !to.vision_input && sends_images(body) {
        return Err("fallback lacks a capability the request needs".into());
    }
    let mut to = Cow::Borrowed(to);
    if !native && to.native_web_search {
        let to = to.to_mut();
        to.native_web_search = false;
        to.gemini_mixed_tools = false;
    }
    if from.protocol == to.protocol {
        return retarget(from, &to, body);
    }
    if !from.protocol.is_chat() {
        return Err("only a Chat request is rebuilt in another protocol".into());
    }
    let mut layout = chat_layout(body)?;
    layout["model"] = json!(to.model);
    layout["max_tokens"] = json!(to.max_output);
    to.protocol.request(layout, &to, task)
}

/// What a walk's caller decides: how a fallback's body is built from the request its head
/// was sent, and what an incomplete answer is recorded as.
pub(crate) struct Caller<'a> {
    pub task: Option<&'a Task>,
    /// Main-chain requests stay on their head's protocol: compaction and history read the
    /// stored transcript back in that protocol.
    pub same_protocol: bool,
    /// A request whose bytes belong to no model protocol (a JEV route) never falls back.
    pub fixed: bool,
    /// What the caller sets on a body after building it for a profile.
    pub finish: fn(&Config, &mut Value),
    pub incomplete: &'a str,
}

pub(crate) fn finished(_: &Config, _: &mut Value) {}

/// The first hop after `after` that can carry the request: valid for the purpose, on a
/// protocol the request may take, and able to hold its body. A hop passed over is neither
/// reserved nor sent (oracle executor: capability and capacity refusals skip the hop).
fn next(
    head: &Config,
    after: usize,
    logical: &Value,
    caller: &Caller,
) -> Result<Option<(Hop, Config)>> {
    for index in after + 1..=fallbacks(head).len() {
        let Ok(cfg) = hop(head, index) else {
            continue;
        };
        if caller.same_protocol && cfg.protocol != head.protocol {
            continue;
        }
        let Ok(mut body) = shape(head, &cfg, logical, caller.task) else {
            continue;
        };
        (caller.finish)(&cfg, &mut body);
        let limit = input_budget(
            cfg.max_input_tokens,
            cfg.context_window,
            u64::try_from(cfg.max_output)?,
        );
        if limit.is_some_and(|limit| estimate(&cfg, &body) > limit) {
            continue;
        }
        let mut hop = route(head, index)?;
        hop.request = Some(body.to_string());
        hop.output = Some(cfg.max_output);
        return Ok(Some((hop, cfg)));
    }
    Ok(None)
}

/// Between hops only a definite budget exhaustion ends the chain on the refusal already
/// recorded; any other failure keeps its type and reaches the caller.
fn advance(granted: Result<Value>) -> Result<Option<Value>> {
    match granted {
        Ok(granted) if granted["dispatch_now"] == true => Ok(Some(granted)),
        Ok(_) => Ok(None),
        Err(error) if error.is::<BudgetExhausted>() => Ok(None),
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

/// Sends one logical request from its granted first permit along the head's frozen chain.
/// It records every attempt that ends without an answer to judge, and moves on only past a
/// refusal that proves the provider never accepted the request, and only when the request
/// carries no provider state of the hop that answered it before.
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
    S: FnMut(Config, String) -> SF,
    SF: Future<Output = Option<Exchange>>,
{
    let mut index = usize::try_from(permit["hop"].as_i64().ok_or("missing hop")?)?;
    let mut cfg = hop(head, index)?;
    // A request that carries a hop's provider state stays on that hop (oracle executor).
    let movable = permit["continuation"].is_null() && !caller.fixed;
    let logical: Value = serde_json::from_str(
        permit["request_raw"]
            .as_str()
            .ok_or("missing paid request bytes")?,
    )?;
    loop {
        let attempt = permit["attempt"]
            .as_str()
            .ok_or("missing physical attempt")?
            .to_owned();
        let raw = permit["request_raw"]
            .as_str()
            .ok_or("missing paid request bytes")?
            .to_owned();
        let Some(exchange) = send(cfg.clone(), raw.clone()).await else {
            attempt::invoke(store, Action::Unknown { attempt }).await?;
            return Ok(Walk::Interrupted);
        };
        let receipt = match exchange {
            Exchange::NotSent(refusal, _) => {
                attempt::invoke(
                    store,
                    Action::NotSent {
                        attempt,
                        refusal: refusal.into(),
                    },
                )
                .await?
            }
            Exchange::Unknown(_) => {
                attempt::invoke(store, Action::Unknown { attempt }).await?;
                return Ok(Walk::Settled);
            }
            Exchange::Answer {
                status,
                bytes,
                complete,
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
                            diagnostic: caller.incomplete.into(),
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
                    },
                )
                .await?
            }
        };
        if !movable || receipt["not_accepted"] != true {
            return Ok(Walk::Settled);
        }
        let Some((hop, next_cfg)) = next(head, index, &logical, &caller)? else {
            return Ok(Walk::Settled);
        };
        let next_index = usize::try_from(hop.index)?;
        let Some(granted) = advance(dispatch(hop).await)? else {
            return Ok(Walk::Settled);
        };
        permit = granted;
        index = next_index;
        cfg = next_cfg;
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

    fn on(protocol: &str, vision: bool) -> Config {
        let mut value = profile("p", "http://127.0.0.1:9/v1", false, vec![]);
        value["protocol"] = json!(protocol);
        value["vision_input"] = json!(vision);
        serde_json::from_value(value).unwrap()
    }

    #[test]
    fn a_fallback_encodes_an_image_in_its_own_protocol() {
        let body = json!({"model":"p-model","max_tokens":100,"stream":false,"messages":[
            {"role":"user","content":"look"},
            {"role":"user","content":[{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"}}]}]});
        let out = shape(&on("chat", true), &on("openai_responses", true), &body, None).unwrap();
        let image = out["input"]
            .as_array()
            .unwrap()
            .iter()
            .flat_map(|item| item["content"].as_array().into_iter().flatten())
            .find(|part| part["type"] == "input_image")
            .cloned();
        assert_eq!(
            image,
            Some(json!({"type":"input_image","image_url":"data:image/png;base64,AAAA"}))
        );
    }

    #[test]
    fn audio_needs_an_audio_protocol_rather_than_image_input() {
        let body = json!({"contents":[{"role":"user","parts":[{"text":"listen"}]},
            {"role":"user","parts":[{"inlineData":{"mimeType":"audio/wav","data":"AAAA"}}]}],
            "generationConfig":{"maxOutputTokens":100}});
        assert!(shape(&on("gemini", false), &on("gemini", false), &body, None).is_ok());
    }

    #[test]
    fn only_budget_exhaustion_between_hops_settles_on_the_earlier_refusal() {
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
