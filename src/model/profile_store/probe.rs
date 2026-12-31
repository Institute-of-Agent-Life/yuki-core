//! Explicit one-shot Admin probes. Drafts and replies never enter Work or its ledger.
use super::{Request, Service, catalog, files, invoke, runtime};
use crate::{
    Result, model::chain, operator::config::Authority, runtime::main::Config, store::Store,
};
use serde_json::{Value, json};
use std::time::{Duration, Instant};

/// `trial` is the request of a chat turn: the profile keeps its own parameters, protocol and search, with
/// the given ones laid over it. The answer names the revision of the file it was read from.
fn connection(
    service: &Service,
    input: &Value,
    discover: bool,
    trial: Option<&Value>,
) -> Result<(Config, u64)> {
    let saved = input.get("profile_id").is_some();
    catalog::validate(
        if saved {
            "SavedModelConnection"
        } else if discover {
            "DraftModelDiscovery"
        } else {
            "DraftModelTest"
        },
        input,
    )?;
    let bundle = files::Bundle::read(&service.root, &service.filename)?;
    let (id, mut profile, headers, connect) = if saved {
        let id = input["profile_id"].as_str().ok_or("validation_error")?;
        let original = bundle
            .configuration
            .as_ref()
            .ok_or("configuration_unavailable")?;
        let document = catalog::Catalog::parse(std::str::from_utf8(&original.data)?)?;
        (
            id.to_owned(),
            document.public["profiles"]
                .get(id)
                .cloned()
                .ok_or("not_found")?,
            document.raw["profiles"][id].get("headers").cloned(),
            // Outside the v4 document, like headers; dispatch reads it, so the probe does too.
            document.raw["profiles"][id]
                .get("connect_timeout_seconds")
                .cloned(),
        )
    } else if discover {
        let mut profile = input["draft_connection"].clone();
        profile["model"] = json!("discovery");
        profile["default_temperature"] = json!(0);
        profile["default_max_output_tokens"] = json!(1);
        ("discovery".into(), profile, None, None)
    } else {
        (
            input["draft_profile"]["id"]
                .as_str()
                .ok_or("validation_error")?
                .into(),
            input["draft_profile"].clone(),
            None,
            None,
        )
    };
    // Probe policy applies only to this ephemeral copy, including a saved profile.
    let fields = profile.as_object_mut().ok_or("validation_error")?;
    if let Some(changes) = trial.and_then(Value::as_object) {
        for (field, value) in changes {
            fields.remove(&format!("{field}_env"));
            fields.insert(field.clone(), value.clone());
        }
    } else {
        fields.remove("thinking_mode");
        fields.remove("reasoning_effort_env");
        fields.insert("thinking_enabled".into(), json!(false));
        fields.insert("search_mode".into(), Value::Null);
    }
    fields.insert("max_retries".into(), json!(0));
    fields
        .entry("protocol")
        .or_insert(json!("chat_completions"));
    let limit = profile["default_max_output_tokens"]
        .as_i64()
        .ok_or("validation_error")?;
    profile["default_max_output_tokens"] = json!(if trial.is_some() {
        limit
    } else {
        limit.min(16)
    });
    let mut keys = bundle.keys;
    if let Some(secret) = input["api_key"].as_str() {
        if secret.trim().is_empty() || secret.len() > 8192 || secret.contains(['\r', '\n']) {
            return Err("validation_error".into());
        }
        let alias = profile["api_key_env"]
            .as_str()
            .filter(|s| !s.is_empty())
            .unwrap_or("ADMIN_PROBE_KEY")
            .to_owned();
        keys.insert(alias.clone(), secret.into());
        profile["api_key_env"] = json!(alias);
    }
    let public = json!({"profiles":{&id:profile}});
    let mut raw = public.clone();
    if let Some(headers) = headers {
        raw["profiles"][&id]["headers"] = headers;
    }
    if let Some(connect) = connect {
        raw["profiles"][&id]["connect_timeout_seconds"] = connect;
    }
    // A probe tests one connection, never a chain.
    let catalog = catalog::Catalog {
        original: toml_edit::DocumentMut::new(),
        public,
        raw,
        fallbacks: Default::default(),
    };
    runtime::validate_profiles(&catalog)?;
    let cfg = runtime::compile_connection(service, &catalog, &keys, &id, false)?;
    if cfg.credentials.as_ref().is_some_and(|held| held.missing) {
        return Err("provider_credential_unavailable".into());
    }
    Ok((cfg, bundle.revision))
}

pub(crate) fn status_error(status: u16, raw: &[u8], discover: bool) -> Option<&'static str> {
    if (200..300).contains(&status) {
        return None;
    }
    Some(match status {
        401 | 403 => "authentication",
        429 if crate::model::attempt::refusal(429, &String::from_utf8_lossy(raw)).0
            == "quota_exhausted" =>
        {
            "quota"
        }
        429 => "rate_limit",
        408 | 504 => "timeout",
        404 | 405 | 501 if discover => "unsupported",
        500..=599 => "unavailable",
        _ => "protocol",
    })
}
pub(crate) fn transport_error(error: &(dyn std::error::Error + 'static)) -> &'static str {
    if error
        .downcast_ref::<reqwest::Error>()
        .is_some_and(reqwest::Error::is_timeout)
    {
        "timeout"
    } else {
        "unavailable"
    }
}
async fn discover(
    client: &reqwest::Client,
    cfg: &Config,
) -> std::result::Result<Value, &'static str> {
    let profile = &cfg.profile_binding.as_ref().ok_or("configuration")?.profile;
    let base = profile["base_url"]
        .as_str()
        .ok_or("configuration")?
        .trim_end_matches('/');
    let seconds = profile["timeout_seconds"].as_f64().ok_or("configuration")?;
    let client = chain::client_for(client, cfg).map_err(|_| "configuration")?;
    let mut request = client
        .get(format!("{base}/models"))
        .timeout(Duration::try_from_secs_f64(seconds).map_err(|_| "configuration")?);
    let credentials = cfg.credentials.as_ref().ok_or("configuration")?;
    for (key, value) in &credentials.headers {
        request = request.header(key, value);
    }
    if cfg.protocol.is_messages() {
        request = request.header("anthropic-version", "2023-06-01");
    }
    if let Some(key) = &credentials.key {
        request = if cfg.protocol.is_messages() {
            request.header("x-api-key", key)
        } else if cfg.protocol.is_gemini() {
            request.header("x-goog-api-key", key)
        } else {
            request.bearer_auth(key)
        };
    }
    let mut response = request.send().await.map_err(|e| transport_error(&e))?;
    let status = response.status().as_u16();
    let mut bytes = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(|e| transport_error(&e))? {
        if bytes.len() + chunk.len() > 2 * 1024 * 1024 {
            return Err("protocol");
        }
        bytes.extend(chunk);
    }
    if let Some(error) = status_error(status, &bytes, true) {
        return Err(error);
    }
    let data: Value = serde_json::from_slice(&bytes).map_err(|_| "protocol")?;
    let (field, id, title) = if cfg.protocol.is_gemini() {
        ("models", "name", "displayName")
    } else {
        ("data", "id", "display_name")
    };
    let mut models = Vec::new();
    for item in data[field].as_array().ok_or("protocol")? {
        let mut model = json!({"id":item[id].as_str().ok_or("protocol")?});
        if let Some(name) = item[title].as_str() {
            model["display_name"] = json!(name);
        }
        models.push(model);
    }
    Ok(json!({"models":models,"error_category":null}))
}
async fn test(
    client: &reqwest::Client,
    cfg: &Config,
    tools: Option<Vec<Value>>,
) -> std::result::Result<Value, &'static str> {
    let mut layout = json!({"model":cfg.model,"max_tokens":cfg.max_output,
        "messages":[{"role":"user","content":"Reply OK."}],"stream":false});
    // A chat's own trial tells its sender apart what the Admin probe's fixed categories do not.
    let trial = tools.is_some();
    if let Some(tools) = tools {
        crate::model::chat::configure(&mut layout, None, tools);
    }
    let body = cfg
        .protocol
        .request(layout, cfg, None)
        .map_err(|_| "unsupported")?;
    let (status, bytes, complete) = match chain::send(client, cfg, &body.to_string()).await {
        crate::model::chain::Exchange::Answer {
            status,
            bytes,
            complete,
            ..
        } => (status, bytes, complete),
        crate::model::chain::Exchange::NotSent(_, error)
        | crate::model::chain::Exchange::Unknown(error) => {
            return Err(transport_error(error.as_ref()));
        }
    };
    if let Some(error) = status_error(status, &bytes, false) {
        let class =
            crate::model::attempt::refusal(status.into(), &String::from_utf8_lossy(&bytes)).0;
        return Err(match class {
            "model_unavailable" if trial => "model_unavailable",
            "invalid_request" if trial => "refused",
            _ => error,
        });
    }
    if !complete {
        return Err("unavailable");
    }
    let raw = std::str::from_utf8(&bytes).map_err(|_| "protocol")?;
    let response: Value = serde_json::from_str(raw).map_err(|_| "protocol")?;
    if !cfg.protocol.complete(&response) {
        return Err("protocol");
    }
    cfg.protocol
        .decode(raw, None, cfg, &body)
        .map_err(|_| "protocol")?;
    Ok(json!({"ok":true,"error_category":null}))
}

pub(crate) async fn run(
    store: &Store,
    authority: Authority,
    method: &str,
    input: &Value,
) -> Result<Value> {
    let discover_models = method == "model.discover";
    invoke(store, Request::ProbeAuth(authority.clone())).await?;
    let service = store
        .profile_files
        .as_ref()
        .ok_or("configuration_unavailable")?;
    let (cfg, _) = connection(service, input, discover_models, None)?;
    ask(store, authority, &cfg, discover_models, None).await
}

/// One real request a chat turn on a saved profile would make: only its input and its retries differ.
pub(crate) struct Trial {
    cfg: Config,
    /// The exact configuration, with the fingerprint of its key and headers.
    pub of: String,
}
impl Trial {
    /// Read from the revision of the file its caller goes by.
    pub(crate) fn of(
        store: &Store,
        profile: &str,
        changes: &Value,
        revision: &Value,
    ) -> Result<Self> {
        let service = store
            .profile_files
            .as_ref()
            .ok_or("configuration_unavailable")?;
        let input = json!({"profile_id":profile});
        let (cfg, read) = connection(service, &input, false, Some(changes))?;
        if json!(read) != *revision {
            return Err("version_conflict".into());
        }
        let of = crate::memory::scope::hash(&json!(cfg));
        Ok(Self { cfg, of })
    }
    pub(crate) async fn send(&self, store: &Store, authority: Authority) -> Result<Value> {
        let mut reader = store.readers().acquire().await?;
        let tools = crate::tools::registry::current(&mut reader, &self.cfg)
            .await?
            .declarations();
        drop(reader);
        ask(store, authority, &self.cfg, false, Some(tools)).await
    }
}

async fn ask(
    store: &Store,
    authority: Authority,
    cfg: &Config,
    discover_models: bool,
    tools: Option<Vec<Value>>,
) -> Result<Value> {
    let started = Instant::now();
    let client = reqwest::Client::builder()
        .redirect(reqwest::redirect::Policy::none())
        .connect_timeout(crate::model::chain::CONNECT_TIMEOUT)
        .build()?;
    // Revoke wins immediately before dispatch and again before publishing the result.
    invoke(store, Request::ProbeAuth(authority.clone())).await?;
    let result = if discover_models {
        discover(&client, cfg).await
    } else {
        test(&client, cfg, tools).await
    };
    invoke(store, Request::ProbeAuth(authority)).await?;
    let mut result = result.unwrap_or_else(|category| {
        if discover_models {
            json!({"models":[],"error_category":category})
        } else {
            json!({"ok":false,"error_category":category})
        }
    });
    if !discover_models {
        result["latency_seconds"] = json!(started.elapsed().as_secs_f64());
    }
    Ok(result)
}
