//! A route's frozen, ordered profile chain, and the physical exchange of one attempt on it.
//!
//! Fallback profiles are compiled into the head's binding, so the contract an execution
//! freezes covers its chain, and an empty chain serializes, and hashes, as before.

#[cfg(test)]
use super::attempt::BudgetExhausted;
use super::attempt::{self, Action, Hop};
use crate::{Result, runtime::main::Config, store::Store};
use serde_json::Value;
use std::{future::Future, time::Duration};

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
    },
}

/// Sends one physical attempt. Only a failure before the connection exists proves the
/// provider never saw the request; a failure after it may follow a paid acceptance.
pub(crate) async fn send(client: &reqwest::Client, cfg: &Config, raw: &str) -> Exchange {
    let request = match prepare(client, cfg, raw) {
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

fn prepare(client: &reqwest::Client, cfg: &Config, raw: &str) -> Result<reqwest::RequestBuilder> {
    let timeout = cfg
        .profile_binding
        .as_ref()
        .map(|binding| {
            binding.profile["timeout_seconds"]
                .as_f64()
                .ok_or("validation_error")
                .map(Duration::try_from_secs_f64)
        })
        .transpose()?
        .transpose()?;
    let connect = cfg
        .profile_binding
        .as_ref()
        .and_then(|binding| binding.profile["connect_timeout_seconds"].as_f64())
        .map(Duration::try_from_secs_f64)
        .transpose()?
        .unwrap_or(CONNECT_TIMEOUT)
        .min(timeout.unwrap_or(Duration::MAX));
    // The shared clients connect within CONNECT_TIMEOUT; another bound needs its own client.
    let owned;
    let client = if connect == CONNECT_TIMEOUT {
        client
    } else {
        owned = reqwest::Client::builder()
            .no_proxy()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .connect_timeout(connect)
            .build()?;
        &owned
    };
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
        if let Some(timeout) = timeout {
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

/// The configuration that sends hop `index`: the head's settings over the fallback's
/// connection. Catalog validation proved the two share every request-shaping field.
pub(crate) fn hop(head: &Config, index: usize) -> Result<Config> {
    let Some(position) = index.checked_sub(1) else {
        return Ok(head.clone());
    };
    let fallback = fallbacks(head)
        .get(position)
        .ok_or("original fallback hop unavailable")?;
    let mut cfg = head.clone();
    cfg.endpoint = fallback.endpoint.clone();
    cfg.model = fallback.model.clone();
    cfg.key_env = None;
    cfg.profile_binding = fallback.profile_binding.clone();
    cfg.credentials = fallback.credentials.clone();
    Ok(cfg)
}

/// What a fallback attempt records about the profile that sends it.
fn route(head: &Config, index: usize) -> Option<Hop> {
    let fallback = fallbacks(head).get(index.checked_sub(1)?)?;
    let binding = fallback.profile_binding.as_ref()?;
    Some(Hop {
        index: i64::try_from(index).ok()?,
        profile_id: Some(binding.id.clone()),
        provider: binding.profile["provider"].as_str().map(str::to_owned),
        model: fallback.model.clone(),
        revision: fallback.contract(),
    })
}

/// An attempt that got a complete answer with a status below 400, for the caller to judge.
pub(crate) struct Answer {
    pub attempt: String,
    pub cfg: Config,
    pub request: String,
    pub status: u16,
    pub bytes: Vec<u8>,
}

/// What a walk does with the permit, or the failure, a further hop's dispatch returned.
fn advance(granted: Result<Value>) -> Result<Option<Value>> {
    match granted {
        Ok(granted) if granted["dispatch_now"] == true => Ok(Some(granted)),
        _ => Ok(None),
    }
}

pub(crate) enum Walk {
    Answer(Box<Answer>),
    /// Every attempt is recorded, and none left an answer to judge.
    Settled,
    /// The caller interrupted a send; that attempt is recorded unknown.
    Interrupted,
}

/// Sends one logical request from its granted first permit along the head's frozen chain.
/// It records every attempt that ends without an answer to judge, and moves to the next hop
/// only past a refusal that proves the provider never accepted the request.
pub(crate) async fn walk<D, DF, S, SF>(
    store: &Store,
    head: &Config,
    mut permit: Value,
    mut dispatch: D,
    mut send: S,
    usage: impl Fn(&Config, &str) -> Value,
    incomplete: &str,
) -> Result<Walk>
where
    D: FnMut(Hop) -> DF,
    DF: Future<Output = Result<Value>>,
    S: FnMut(Config, String) -> SF,
    SF: Future<Output = Option<Exchange>>,
{
    loop {
        let attempt = permit["attempt"]
            .as_str()
            .ok_or("missing physical attempt")?
            .to_owned();
        let index = usize::try_from(permit["hop"].as_i64().ok_or("missing hop")?)?;
        let cfg = hop(head, index)?;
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
                            diagnostic: incomplete.into(),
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
        let Some(next) = route(head, index + 1).filter(|_| receipt["not_accepted"] == true) else {
            return Ok(Walk::Settled);
        };
        // A hop the root cannot pay for ends the chain on the refusal already recorded.
        let Some(granted) = advance(dispatch(next).await)? else {
            return Ok(Walk::Settled);
        };
        permit = granted;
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
