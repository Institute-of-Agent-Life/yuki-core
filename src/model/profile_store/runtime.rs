use super::{Service, catalog::Catalog};
use crate::{Result, model::wire::Protocol, runtime::main::Config, store::Store};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::{collections::BTreeMap, sync::Arc};

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Binding {
    pub id: String,
    pub profile: Value,
    pub credential_hash: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub search_profile: Option<Box<Config>>,
    /// The route's ordered fallback profiles. Serialized only when present, so a route
    /// without fallbacks freezes the same contract it did before chains existed.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub fallbacks: Vec<Config>,
}

impl Binding {
    pub(crate) fn declares(&self, capability: &str) -> bool {
        self.profile["capabilities"]
            .as_array()
            .is_some_and(|caps| caps.iter().any(|cap| cap == capability))
    }
}

#[derive(Clone, Serialize)]
pub(crate) struct Credentials {
    pub key: Option<String>,
    pub headers: BTreeMap<String, String>,
    /// The profile names a key that is not there: it loads, and fails at its first use, unsent.
    #[serde(skip_serializing_if = "present")]
    pub missing: bool,
}

/// Left out of the digest of a connection that has what it needs, whose identity is kept in records.
fn present(missing: &bool) -> bool {
    !missing
}

/// A field as it takes effect: the variable it names, else what the file says.
fn in_effect(profile: &Value, field: &str) -> Result<Value> {
    let Some(name) = profile[format!("{field}_env")].as_str() else {
        return Ok(profile[field].clone());
    };
    let value = std::env::var(name)
        .ok()
        .filter(|value| !value.is_empty())
        .ok_or("profile_environment_unavailable")?;
    Ok(json!(value))
}

/// Where a connection sends its requests, and with them its key.
pub(crate) fn address(connection: &Value) -> Result<Option<String>> {
    let address = in_effect(connection, "base_url")?;
    Ok(address
        .as_str()
        .filter(|url| !url.is_empty())
        .map(str::to_owned))
}

pub(super) fn resolve(profile: &Value) -> Result<Value> {
    let mut resolved = profile.clone();
    for field in ["base_url", "model"] {
        let alias = format!("{field}_env");
        if profile[&alias].is_string() {
            resolved[field] = in_effect(profile, field)?;
        }
        resolved
            .as_object_mut()
            .ok_or("validation_error")?
            .remove(&alias);
    }
    if let Some(alias) = profile["reasoning_effort_env"].as_str()
        && let Ok(value) = std::env::var(alias)
        && !value.is_empty()
    {
        resolved["reasoning_effort"] = json!(value);
    }
    let object = resolved.as_object_mut().ok_or("validation_error")?;
    object.remove("reasoning_effort_env");
    object.entry("reasoning_effort").or_insert(json!("medium"));
    object.entry("thinking_enabled").or_insert(json!(true));
    if let Some(mode) = object.remove("thinking_mode") {
        resolved["thinking_enabled"] = match mode.as_str() {
            Some("enabled") => json!(true),
            Some("disabled") => json!(false),
            Some("configurable") => Value::Null,
            _ => return Err("validation_error".into()),
        };
    }
    Ok(resolved)
}

pub(super) fn options(profile: &Value) -> Result<Value> {
    let vendor = profile["provider"]
        .as_str()
        .ok_or("validation_error")?
        .to_ascii_lowercase();
    let mut options = json!({"reasoning":"effort","token_field":"max_tokens",
        "send_temperature":false,"send_tool_choice":true,"replay_reasoning":true,
        "reasoning_split":false,"send_reasoning_effort":false,"native_web_search":false,
        "thinking_budget_tokens":4096,"include_reasoning":null,"reasoning_format":null,
        "tool_image_detail":null,"tool_image_media_resolution":null});
    match vendor.as_str() {
        "openai" | "azure_openai" => {
            options["token_field"] = json!("max_completion_tokens");
            options["replay_reasoning"] = json!(false);
            // The model sees the picture a tool gave, never the vendor's smaller copy.
            options["tool_image_detail"] = json!("original");
        }
        "deepseek" => {
            options["reasoning"] = json!("thinking");
            options["send_tool_choice"] = json!(false);
            options["send_reasoning_effort"] = json!(true);
        }
        "qwen" => options["reasoning"] = json!("enable_thinking"),
        "moonshot" | "zhipu" | "doubao" => {
            options["reasoning"] = json!("thinking");
            options["send_reasoning_effort"] = json!(vendor == "doubao");
        }
        "minimax" => {
            options["reasoning"] = json!("builtin");
            options["reasoning_split"] = json!(true);
        }
        "openrouter" => options["reasoning"] = json!("openrouter"),
        "groq" => {
            options["token_field"] = json!("max_completion_tokens");
            options["include_reasoning"] = json!(true);
        }
        "gemini" => options["reasoning"] = json!("gemini"),
        _ => {}
    }
    if let Some(overrides) = profile["wire_options"].as_object() {
        for (name, value) in overrides {
            options[name] = value.clone();
        }
    }
    Ok(options)
}

pub(super) fn validate_profiles(catalog: &Catalog) -> Result<()> {
    let metadata = super::catalog::metadata()?;
    let validator = jsonschema::validator_for(&metadata["profile_schema"])?;
    for (id, profile) in catalog.public["profiles"]
        .as_object()
        .ok_or("validation_error")?
    {
        let mut profile = resolve(profile)?;
        profile["id"] = json!(id);
        if !validator.is_valid(&profile) {
            return Err("validation_error".into());
        }
        let timeout = profile["timeout_seconds"]
            .as_f64()
            .ok_or("validation_error")?;
        std::time::Duration::try_from_secs_f64(timeout).map_err(|_| "validation_error")?;
        if let Some(base) = profile["base_url"]
            .as_str()
            .filter(|value| !value.is_empty())
        {
            let url = reqwest::Url::parse(base).map_err(|_| "validation_error")?;
            if !url.username().is_empty()
                || url.password().is_some()
                || url.query().is_some()
                || url.fragment().is_some()
            {
                return Err("validation_error".into());
            }
        }
        if let Some(options) = profile["wire_options"].as_object() {
            let (allowed, modes): (&[&str], &[&str]) =
                match profile["protocol"].as_str().unwrap_or("chat_completions") {
                    "responses" => (&["tool_image_detail"], &[]),
                    "anthropic_messages" => (
                        &["reasoning", "thinking_budget_tokens"],
                        &["effort", "budget"],
                    ),
                    "gemini" => (
                        &[
                            "reasoning",
                            "thinking_budget_tokens",
                            "send_temperature",
                            "tool_image_media_resolution",
                        ],
                        &["gemini", "budget"],
                    ),
                    _ => (
                        &[],
                        &[
                            "effort",
                            "thinking",
                            "enable_thinking",
                            "openrouter",
                            "builtin",
                        ],
                    ),
                };
            if !allowed.is_empty() && options.keys().any(|key| !allowed.contains(&key.as_str()))
                || options
                    .get("reasoning")
                    .and_then(Value::as_str)
                    .is_some_and(|mode| !modes.contains(&mode))
            {
                return Err("validation_error".into());
            }
        }
    }
    for (name, schema) in metadata["connection_schemas"]
        .as_object()
        .ok_or("validation_error")?
    {
        let Some(connection) = catalog.public.get(name).filter(|value| !value.is_null()) else {
            continue;
        };
        if !jsonschema::validator_for(schema)?.is_valid(connection) {
            return Err("validation_error".into());
        }
        let has_endpoint = connection["base_url"]
            .as_str()
            .is_some_and(|v| !v.is_empty())
            || (name == "asr"
                && connection["base_url_env"]
                    .as_str()
                    .is_some_and(|v| !v.is_empty()));
        if name != "search"
            && connection["enabled"] != false
            && (!has_endpoint || connection["model"].as_str().is_none_or(str::is_empty))
        {
            return Err("validation_error".into());
        }
    }
    Ok(())
}

pub(super) fn compile(
    service: &Service,
    catalog: &Catalog,
    keys: &BTreeMap<String, String>,
) -> Result<BTreeMap<String, Config>> {
    validate_profiles(catalog)?;
    let mut profiles = BTreeMap::new();
    for id in catalog.public["profiles"]
        .as_object()
        .ok_or("validation_error")?
        .keys()
    {
        profiles.insert(id.clone(), compile_profile(service, catalog, keys, id)?);
    }
    let original = profiles.clone();
    for (id, cfg) in &mut profiles {
        let connection = catalog.public["profiles"][id]["search_connection"]
            .as_str()
            .or_else(|| catalog.public["search_connection"].as_str());
        if let Some(name) = connection {
            cfg.profile_binding
                .as_mut()
                .ok_or("validation_error")?
                .search_profile = Some(Box::new(
                original.get(name).ok_or("validation_error")?.clone(),
            ));
        } else if service.own_search && own_search(cfg).is_none() {
            // Its vendor offers no search, so the Agent is not told of one.
            cfg.bridge_search = false;
            cfg.bridge_search_limit = None;
        }
    }
    let mut routes = BTreeMap::new();
    for task in super::catalog::TASKS {
        let id = catalog.public["routes"][task]
            .as_str()
            .ok_or("validation_error")?;
        let mut route = profiles.get(id).ok_or("validation_error")?.clone();
        for fallback in catalog.fallbacks.get(task).into_iter().flatten() {
            // A fallback only answers the head's request; search stays the head's.
            let fallback = original.get(fallback).ok_or("validation_error")?.clone();
            fits(task, &route, &fallback)?;
            route
                .profile_binding
                .as_mut()
                .ok_or("validation_error")?
                .fallbacks
                .push(fallback);
        }
        routes.insert(task.to_owned(), route);
    }
    for (id, profile) in profiles {
        routes.insert(format!("profile:{id}"), profile);
    }
    Ok(routes)
}

/// A fallback must offer what every request of its route is built to need, or it could never
/// be sent and the route is refused when it is installed: the tools or the structured output
/// the head's structured mode asks for (oracle profiles.py), and a format for a plain JSON
/// mode. Each hop builds its own body for its own protocol from the logical request; what a
/// single request needs beyond this (a schema mode its purpose sets, native search, media)
/// skips the hop before it is reserved. Plain Chat tool calls carry no provider state, so a
/// tool-calling chain that a Chat profile answered returns to its head, and a head of another
/// protocol is not asked to replay that history (oracle fallback_problem).
fn fits(task: &str, head: &Config, fallback: &Config) -> Result<()> {
    if matches!(task, "chat_agent" | "plugin_agent_session")
        && fallback.protocol.is_chat()
        && !head.protocol.is_chat()
    {
        return Err("validation_error".into());
    }
    let profile = |cfg: &Config| -> Result<Value> {
        Ok(cfg
            .profile_binding
            .as_ref()
            .ok_or("validation_error")?
            .profile
            .clone())
    };
    let needed = super::catalog::needed(&profile(head)?);
    let offered = profile(fallback)?["capabilities"].clone();
    if needed.is_some_and(|needed| {
        !offered
            .as_array()
            .is_some_and(|caps| caps.iter().any(|cap| cap == needed))
    }) {
        return Err("validation_error".into());
    }
    Ok(())
}

fn compile_profile(
    service: &Service,
    catalog: &Catalog,
    keys: &BTreeMap<String, String>,
    id: &str,
) -> Result<Config> {
    compile_connection(service, catalog, keys, id, true)
}

pub(super) fn compile_connection(
    service: &Service,
    catalog: &Catalog,
    keys: &BTreeMap<String, String>,
    id: &str,
    retain_credentials: bool,
) -> Result<Config> {
    let mut profile = resolve(&catalog.public["profiles"][id])?;
    let mut cfg = service.baseline.clone();
    let provider = profile["provider"]
        .as_str()
        .ok_or("validation_error")?
        .to_ascii_lowercase();
    let native = service.allow_native.unwrap_or(true)
        && matches!(profile["search_mode"].as_str(), Some("native" | "both"));
    cfg.protocol = match profile["protocol"].as_str().unwrap_or("chat_completions") {
        "chat_completions" => Protocol::Chat,
        "responses"
            if provider == "deepseek" && native && profile["model"] == "deepseek-v4-pro" =>
        {
            Protocol::DeepseekResponses
        }
        // Existing profiles without native search retain the fixed v4 wire.
        "responses" if provider == "deepseek" => Protocol::DeepseekResponsesLegacy,
        "responses" => Protocol::OpenaiResponses,
        "anthropic_messages" => Protocol::AnthropicMessages,
        "gemini" => Protocol::Gemini,
        _ => return Err("validation_error".into()),
    };
    cfg.model = profile["model"]
        .as_str()
        .ok_or("validation_error")?
        .to_owned();
    let base = profile["base_url"]
        .as_str()
        .ok_or("validation_error")?
        .trim_end_matches('/');
    cfg.endpoint = if cfg.protocol.is_gemini() {
        format!(
            "{base}/models/{}:generateContent",
            cfg.model.strip_prefix("models/").unwrap_or(&cfg.model)
        )
    } else {
        let suffix = if cfg.protocol.is_chat() {
            "chat/completions"
        } else if cfg.protocol.is_messages() {
            "messages"
        } else {
            "responses"
        };
        format!("{base}/{suffix}")
    };
    cfg.max_output = profile["default_max_output_tokens"]
        .as_i64()
        .ok_or("validation_error")?;
    if let Some(limit) = profile["max_output_tokens_limit"].as_i64() {
        cfg.max_output = cfg.max_output.min(limit);
    }
    cfg.max_input_tokens = profile["max_input_tokens"].as_u64();
    cfg.context_window = profile["context_window_tokens"].as_u64();
    let thinking = profile["thinking_enabled"] == true;
    cfg.reasoning_effort = if thinking {
        profile["reasoning_effort"].as_str().map(str::to_owned)
    } else {
        None
    };
    cfg.messages_thinking = cfg.protocol.is_messages() && thinking;
    cfg.thinking_budget = None;
    let options = options(&profile)?;
    if cfg.messages_thinking && options["reasoning"] == "budget" {
        cfg.thinking_budget = options["thinking_budget_tokens"].as_i64();
        cfg.reasoning_effort = None;
    }
    if cfg.protocol.is_chat() {
        cfg.reasoning_effort = None;
    }
    cfg.vision_input = profile["capabilities"]
        .as_array()
        .is_some_and(|caps| caps.iter().any(|cap| cap == "image_input"));
    if native
        && (cfg.protocol.is_chat()
            || provider == "deepseek"
                && !matches!(
                    cfg.protocol,
                    Protocol::DeepseekResponses | Protocol::AnthropicMessages
                ))
    {
        return Err("unsupported_profile_feature".into());
    }
    cfg.native_web_search = native;
    cfg.gemini_mixed_tools = cfg.protocol.is_gemini() && native;
    cfg.bridge_search = service.baseline.bridge_search
        && !matches!(profile["search_mode"].as_str(), Some("native" | "disabled"));
    profile["wire_options"] = options;
    let alias = profile["api_key_env"]
        .as_str()
        .filter(|value| !value.is_empty());
    let key = alias
        .and_then(|name| keys.get(name).cloned().or_else(|| std::env::var(name).ok()))
        .filter(|key| !key.is_empty());
    let missing = alias.is_some() && key.is_none();
    let headers: BTreeMap<String, String> = catalog.raw["profiles"][id]
        .get("headers")
        .cloned()
        .map(serde_json::from_value)
        .transpose()
        // Its own message quotes the header.
        .map_err(|_| "validation_error")?
        .unwrap_or_default();
    for (name, value) in &headers {
        if matches!(
            name.to_ascii_lowercase().as_str(),
            "authorization"
                | "api-key"
                | "x-api-key"
                | "x-goog-api-key"
                | "host"
                | "content-length"
        ) {
            return Err("validation_error".into());
        }
        reqwest::header::HeaderName::from_bytes(name.as_bytes()).map_err(|_| "validation_error")?;
        reqwest::header::HeaderValue::from_str(value).map_err(|_| "validation_error")?;
    }
    // Bounds only the connect phase, never past the whole request (oracle #697).
    if let Some(connect) = catalog.raw["profiles"][id].get("connect_timeout_seconds") {
        let connect = connect
            .as_f64()
            .filter(|n| n.is_finite() && *n > 0.0)
            .ok_or("validation_error")?;
        let timeout = profile["timeout_seconds"]
            .as_f64()
            .ok_or("validation_error")?;
        profile["connect_timeout_seconds"] = json!(connect.min(timeout));
    }
    let credentials = Arc::new(Credentials {
        key,
        headers,
        missing,
    });
    let hash = super::digest(&serde_json::to_vec(&*credentials)?);
    if retain_credentials {
        service
            .credentials
            .write()
            .map_err(|_| "configuration_unavailable")?
            .insert(hash.clone(), credentials.clone());
    }
    cfg.key_env = None;
    cfg.credentials = Some(credentials);
    cfg.profile_binding = Some(Binding {
        id: id.into(),
        profile,
        credential_hash: hash,
        search_profile: None,
        fallbacks: Vec::new(),
    });
    cfg.validate()?;
    // Validate the complete provider request before accepting an editable profile.
    cfg.protocol.request(
        json!({"model":cfg.model,"max_tokens":cfg.max_output,"messages":[],"stream":false}),
        &cfg,
        None,
    )?;
    Ok(cfg)
}

pub(crate) fn hydrate(service: &Service, cfg: &mut Config) -> Result<()> {
    if let Some(binding) = &mut cfg.profile_binding {
        for fallback in &mut binding.fallbacks {
            hydrate(service, fallback)?;
        }
        cfg.credentials = service
            .credentials
            .read()
            .map_err(|_| "configuration_unavailable")?
            .get(&binding.credential_hash)
            .cloned();
    }
    Ok(())
}

/// A task changes model selection only; the installed consumer retains its budgets,
/// network authority and tool policy. This runs before reserving the logical request.
pub(crate) async fn select(
    db: &mut SqliteConnection,
    baseline: &Config,
    task: &str,
) -> Result<Config> {
    if !super::catalog::TASKS.contains(&task) {
        return Err("unsupported_model_task".into());
    }
    let value: Option<String> =
        sqlx::query_scalar("SELECT value FROM core_meta WHERE key='model-profile-routes'")
            .fetch_optional(db)
            .await?;
    let Some(value) = value else {
        return if baseline.profile_task.is_some() {
            Err("model_profile_catalog_unavailable".into())
        } else {
            Ok(baseline.clone())
        };
    };
    let routes: BTreeMap<String, Config> = serde_json::from_str(&value)?;
    let selected = routes.get(task).ok_or("model_profile_route_unavailable")?;
    project(baseline, selected)
}

/// A memory task is not asked of a profile that cannot give its structured answer: an older model file may
/// still route it there.
pub(crate) fn answers(cfg: &Config, task: &str) -> bool {
    !super::catalog::MEMORY.contains(&task)
        || cfg.profile_binding.as_ref().is_none_or(|binding| {
            super::catalog::needed(&binding.profile).is_none_or(|needed| binding.declares(needed))
        })
}

pub(crate) fn project(baseline: &Config, selected: &Config) -> Result<Config> {
    let mut cfg = baseline.clone();
    cfg.protocol = selected.protocol;
    cfg.endpoint = selected.endpoint.clone();
    cfg.model = selected.model.clone();
    cfg.key_env = None;
    cfg.profile_binding = selected.profile_binding.clone();
    cfg.credentials = selected.credentials.clone();
    cfg.reasoning_effort = selected.reasoning_effort.clone();
    cfg.messages_thinking = selected.messages_thinking;
    cfg.thinking_budget = selected.thinking_budget;
    cfg.vision_input = selected.vision_input;
    cfg.native_web_search = selected.native_web_search;
    cfg.gemini_mixed_tools = selected.gemini_mixed_tools;
    cfg.max_input_tokens = selected.max_input_tokens;
    cfg.context_window = selected.context_window;
    let profile = &selected
        .profile_binding
        .as_ref()
        .ok_or("model_profile_route_unavailable")?
        .profile;
    cfg.max_output = profile["default_max_output_tokens"]
        .as_i64()
        .unwrap_or(baseline.max_output)
        .min(baseline.max_output);
    if let Some(limit) = profile["max_output_tokens_limit"].as_i64() {
        cfg.max_output = cfg.max_output.min(limit);
    }
    cfg.validate()?;
    Ok(cfg)
}

/// The main model's own key and model, at the address and protocol where its vendor searches; none where the
/// vendor offers no search, or a gateway's path does not tell (oracle search_defaults and
/// vendor_policy.search_endpoint).
fn own_search(main: &Config) -> Option<Config> {
    let mut own = main.clone();
    own.native_web_search = true;
    own.gemini_mixed_tools = false;
    own.tool_choice = None;
    own.binding_endpoint = None;
    let binding = own.profile_binding.as_mut()?;
    if matches!(
        binding.profile["search_mode"].as_str(),
        Some("native" | "both" | "disabled")
    ) {
        return None;
    }
    binding.search_profile = None;
    binding.fallbacks.clear();
    if !matches!(
        main.protocol,
        Protocol::Chat | Protocol::DeepseekResponses | Protocol::DeepseekResponsesLegacy
    ) {
        return Some(own);
    }
    let vendor = binding.profile["provider"].as_str()?.to_ascii_lowercase();
    if matches!(
        vendor.as_str(),
        "groq" | "mistral" | "siliconflow" | "together" | "fake"
    ) {
        return None;
    }
    let mut address = reqwest::Url::parse(binding.profile["base_url"].as_str()?).ok()?;
    // Nothing of an address that carries credentials is used for a second connection.
    if !address.username().is_empty() || address.password().is_some() || address.query().is_some() {
        return None;
    }
    let path = address.path().trim_end_matches('/').to_owned();
    let place = match vendor.as_str() {
        "deepseek" if matches!(path.as_str(), "" | "/v1") => {
            own.protocol = Protocol::AnthropicMessages;
            "/anthropic/v1/messages".to_owned()
        }
        "zhipu" if path == "/api/paas/v4" => {
            own.protocol = Protocol::OpenaiResponses;
            "/api/v1/responses".to_owned()
        }
        "deepseek" | "zhipu" => return None,
        _ => {
            own.protocol = Protocol::OpenaiResponses;
            format!("{path}/responses")
        }
    };
    address.set_path(&place);
    own.endpoint = address.to_string();
    binding.id.push_str("_search");
    binding.profile["thinking_enabled"] = json!(false);
    if let Some(profile) = binding.profile.as_object_mut() {
        profile.remove("reasoning_effort");
    }
    own.reasoning_effort = None;
    own.messages_thinking = false;
    own.thinking_budget = None;
    Some(own)
}

pub(crate) async fn search(
    store: &Store,
    execution: &str,
    baseline: &crate::model::search::Config,
) -> Result<crate::model::search::Config> {
    let mut cfg = baseline.clone();
    if store.profile_files.is_none() {
        return Ok(cfg);
    }
    let main = current(store).await?.ok_or("main_profile_unavailable")?;
    let main = original(store, execution, main).await?;
    let mut selected = main
        .profile_binding
        .as_ref()
        .and_then(|b| b.search_profile.as_deref().cloned());
    if selected.is_none() && baseline.connection.is_none() {
        selected = own_search(&main);
    }
    if let Some(selected) = &selected {
        // Without a policy of its own a search has the main model's budget and may write what its profile says.
        let policy = baseline.connection.clone().unwrap_or_else(|| Config {
            max_output: selected.max_output,
            tool_choice: None,
            binding_endpoint: None,
            ..(*main).clone()
        });
        let mut profile = project(&policy, selected)?;
        profile.native_web_search = true;
        profile.gemini_mixed_tools = false;
        let binding = profile
            .profile_binding
            .as_ref()
            .ok_or("search_profile_unavailable")?;
        // What can search is told by vendor and protocol, not by what the profile declares
        // (oracle vendor_policy.supports_native_search).
        let searches = match selected.protocol {
            Protocol::Chat => binding.profile["wire_options"]["native_web_search"] == true,
            Protocol::DeepseekResponses | Protocol::DeepseekResponsesLegacy => false,
            _ => true,
        };
        if !searches {
            return Err("search_profile_capability_unavailable".into());
        }
        // The oracle does not cut what a search may write down to the limit: it makes no such search
        // (NativeSearchBridge.__init__).
        if let (Some(default), Some(limit)) = (
            binding.profile["default_max_output_tokens"].as_i64(),
            binding.profile["max_output_tokens_limit"].as_i64(),
        ) && default > limit
        {
            return Err("search default exceeds configured provider output limit".into());
        }
        cfg.connection_id = Some(binding.id.clone());
        cfg.credential_namespace = Some(binding.credential_hash.clone());
        ready(store, &mut profile)?;
        cfg.connection = Some(profile);
        cfg.validate()?;
    }
    Ok(cfg)
}

pub(crate) fn structured_mode(
    cfg: &Config,
    default: &crate::model::chat::Mode,
) -> Result<crate::model::chat::Mode> {
    match cfg
        .profile_binding
        .as_ref()
        .and_then(|b| b.profile.get("structured_output_mode"))
    {
        Some(value) if !value.is_null() => Ok(serde_json::from_value(value.clone())?),
        _ => Ok(default.clone()),
    }
}

pub(crate) fn ready(store: &Store, cfg: &mut Config) -> Result<()> {
    if let Some(service) = &store.profile_files {
        hydrate(service, cfg)?;
    }
    if cfg.profile_binding.is_some() && cfg.credentials.is_none() {
        return Err("original_profile_credentials_unavailable".into());
    }
    Ok(())
}

/// Whether chat has a model with what it needs to be asked; nobody is asked (oracle `ModelClientPool.configured`).
pub(crate) async fn configured(store: &Store) -> bool {
    match current(store).await {
        Ok(Some(cfg)) => {
            !cfg.credentials.as_ref().is_some_and(|held| held.missing)
                && cfg
                    .key_env
                    .as_ref()
                    .is_none_or(|name| std::env::var(name).is_ok_and(|key| !key.is_empty()))
        }
        _ => false,
    }
}

pub(crate) async fn current(store: &Store) -> Result<Option<Arc<Config>>> {
    let mut cfg = if let Some(service) = &store.profile_files {
        let value: String =
            sqlx::query_scalar("SELECT value FROM core_meta WHERE key='model-profile-current'")
                .fetch_one(store.readers())
                .await?;
        let mut cfg: Config = serde_json::from_str(&value)?;
        hydrate(service, &mut cfg)?;
        cfg
    } else if let Some(cfg) = &store.main {
        (**cfg).clone()
    } else {
        return Ok(None);
    };
    let mut db = store.readers().acquire().await?;
    if let Some(name) = crate::operator::domain::current_name(&mut db).await? {
        cfg.name = name;
    }
    Ok(Some(Arc::new(cfg)))
}

pub(crate) async fn pin(db: &mut SqliteConnection, execution: &str, cfg: &Config) -> Result<()> {
    let key = format!("model-profile-contract:{}", cfg.contract());
    // The same contract may come with another connect timeout, and the one used last is kept. A profile read under
    // an older contract is not written again: its bytes are what that contract hashes.
    let keep = if cfg.pinned_contract.is_some() {
        "INSERT INTO core_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING"
    } else {
        "INSERT INTO core_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE value<>excluded.value"
    };
    sqlx::query(keep)
        .bind(key)
        .bind(serde_json::to_string(cfg)?)
        .execute(&mut *db)
        .await?;
    let key = format!("model-profile-execution:{execution}");
    let original: String = sqlx::query_scalar("INSERT INTO core_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=core_meta.value RETURNING value")
        .bind(key).bind(cfg.contract()).fetch_one(db).await?;
    if original != cfg.contract() {
        return Err("original_profile_unavailable".into());
    }
    Ok(())
}

pub(crate) async fn original(
    store: &Store,
    execution: &str,
    fallback: Arc<Config>,
) -> Result<Arc<Config>> {
    let contract: Option<String> = sqlx::query_scalar("SELECT value FROM core_meta WHERE key=?1 UNION ALL SELECT profile_contract FROM activations WHERE id=?2 LIMIT 1")
        .bind(format!("model-profile-execution:{execution}")).bind(format!("main:{execution}")).fetch_optional(store.readers()).await?;
    let Some(contract) = contract else {
        let mut cfg = (*fallback).clone();
        if let Some(service) = &store.profile_files {
            hydrate(service, &mut cfg)?;
        }
        return Ok(Arc::new(cfg));
    };
    let value: Option<String> = sqlx::query_scalar("SELECT value FROM core_meta WHERE key=?")
        .bind(format!("model-profile-contract:{contract}"))
        .fetch_optional(store.readers())
        .await?;
    let Some(value) = value else {
        return if fallback.contract() == contract {
            Ok(fallback)
        } else {
            Err("original_profile_unavailable".into())
        };
    };
    let mut cfg = Config::stored(&value, &contract)?;
    if let Some(service) = &store.profile_files {
        hydrate(service, &mut cfg)?;
    }
    Ok(Arc::new(cfg))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_address_is_the_one_in_effect_and_a_missing_variable_is_no_address() {
        let shown = "https://shown.example/v1";
        let plain = json!({"base_url":shown});
        assert_eq!(address(&plain).unwrap().as_deref(), Some(shown));
        // Any variable every process has stands for the address the file does not show.
        let named = json!({"base_url":shown,"base_url_env":"PATH"});
        assert_eq!(address(&named).unwrap(), std::env::var("PATH").ok());
        assert_eq!(
            resolve(&named).unwrap()["base_url"].as_str(),
            address(&named).unwrap().as_deref()
        );
        let missing = json!({"base_url":shown,"base_url_env":"YUKI_NO_SUCH_ADDRESS"});
        assert!(address(&missing).is_err());
    }

    // Upstream: test_native_setup_commits_provider_search_without_tavily, for what the setup's model file runs with.
    #[test]
    fn a_search_is_offered_only_where_the_vendor_has_one() {
        let work = std::env::temp_dir().join(format!("yuki-own-search-{}", std::process::id()));
        std::fs::create_dir_all(&work).unwrap();
        let mut baseline = profile("base", "before", 9, 0.4);
        baseline.bridge_search = true;
        baseline.bridge_search_limit = Some(5);
        baseline.profile_binding = None;
        let mut service =
            Service::open(&work, std::path::Path::new("models.toml"), None, baseline).unwrap();
        for own in [true, false] {
            Arc::get_mut(&mut service).unwrap().own_search = own;
            for (vendor, offered) in [
                ("openai_compatible", true),
                ("groq", false),
                ("deepseek", true),
                ("zhipu", false),
            ] {
                // Zhipu accepts a thinking toggle but not the default medium effort.
                let provider = if vendor == "zhipu" {
                    "provider = 'zhipu'\nreasoning_effort = 'low'".to_owned()
                } else {
                    format!("provider = '{vendor}'")
                };
                let text =
                    super::super::catalog::ORIGINAL.replace("provider = 'fixture'", &provider);
                let catalog = Catalog::parse(&text).unwrap();
                let keys = BTreeMap::from([("MODEL_TEST_KEY".to_owned(), "secret".to_owned())]);
                let main = &compile(&service, &catalog, &keys).unwrap()["chat_agent"];
                // A policy with a connection of its own does not ask the vendor.
                let wanted = offered || !own;
                assert_eq!(main.bridge_search, wanted, "{vendor}");
                assert_eq!(main.bridge_search_limit, wanted.then_some(5), "{vendor}");
            }
        }
        std::fs::remove_dir_all(work).unwrap();
    }

    #[test]
    fn a_main_model_searches_at_its_vendors_own_address() {
        let main = |protocol: Protocol, vendor: &str, base: &str| {
            let mut cfg = profile("main", "chosen", 9, 0.4);
            cfg.protocol = protocol;
            let binding = cfg.profile_binding.as_mut().unwrap();
            binding.profile["provider"] = json!(vendor);
            binding.profile["base_url"] = json!(base);
            cfg
        };
        let found = |cfg: &Config| {
            own_search(cfg).map(|own| (own.endpoint, own.profile_binding.unwrap().id, own.model))
        };
        let told = |url: &str| {
            Some((
                url.to_owned(),
                "main_search".to_owned(),
                "chosen".to_owned(),
            ))
        };
        assert_eq!(
            found(&main(Protocol::Chat, "DeepSeek", "https://d.example/v1/")),
            told("https://d.example/anthropic/v1/messages")
        );
        assert_eq!(
            found(&main(
                Protocol::DeepseekResponsesLegacy,
                "deepseek",
                "https://d.example"
            )),
            told("https://d.example/anthropic/v1/messages")
        );
        assert_eq!(
            found(&main(
                Protocol::Chat,
                "zhipu",
                "https://z.example/api/paas/v4"
            )),
            told("https://z.example/api/v1/responses")
        );
        assert_eq!(
            found(&main(Protocol::Chat, "agm", "https://a.example/v1")),
            told("https://a.example/v1/responses")
        );
        // A gateway's own path does not tell where its search is, and these offer none.
        assert!(
            found(&main(
                Protocol::Chat,
                "deepseek",
                "https://d.example/gate/v1"
            ))
            .is_none()
        );
        assert!(found(&main(Protocol::Chat, "groq", "https://g.example/v1")).is_none());
        for address in [
            "https://me:word@a.example/v1",
            "https://me@a.example/v1",
            "https://a.example/v1?key=word",
        ] {
            assert!(found(&main(Protocol::Chat, "agm", address)).is_none());
        }
        let same = main(Protocol::Gemini, "gemini", "https://g.example/v1beta");
        let own = found(&same).unwrap();
        assert_eq!((own.0, own.1.as_str()), (same.endpoint, "main"));
        let mut inline = main(Protocol::Chat, "agm", "https://a.example/v1");
        inline.profile_binding.as_mut().unwrap().profile["search_mode"] = json!("native");
        assert!(found(&inline).is_none());
    }

    fn profile(id: &str, model: &str, port: u16, temperature: f64) -> Config {
        serde_json::from_value(json!({"model":model,"endpoint":format!("http://127.0.0.1:{port}/v1/chat/completions"),
            "name":"Yuki","merge_ms":0,"max_input_units":200000,"max_output":128,"root_slots":5,
            "profile_binding":{"id":id,"credential_hash":id,"profile":{"id":id,"model":model,"provider":"fixture",
                "base_url":format!("http://127.0.0.1:{port}/v1"),"timeout_seconds":10.0,"default_temperature":temperature,
                "capabilities":["tools"]}}}))
        .unwrap()
    }

    #[test]
    fn an_empty_chain_freezes_the_contract_it_had_before() {
        let head = profile("head", "head-model", 1, 0.4);
        let value = serde_json::to_value(&head).unwrap();
        assert!(value["profile_binding"].get("fallbacks").is_none());
        let mut chained = head.clone();
        let fallback = profile("backup", "backup-model", 2, 0.4);
        fits("chat_agent", &chained, &fallback).unwrap();
        chained
            .profile_binding
            .as_mut()
            .unwrap()
            .fallbacks
            .push(fallback);
        assert_ne!(chained.contract(), head.contract());
    }

    #[test]
    fn a_capable_head_may_fall_back_to_a_profile_of_another_protocol() {
        let head = profile("head", "head-model", 1, 0.4);
        let mut responses = profile("responses", "responses-model", 2, 0.9);
        responses.protocol = Protocol::OpenaiResponses;
        responses.max_output = 256;
        fits("chat_agent", &head, &responses).unwrap();
        // Each hop builds its own body from the logical request, so a Chat fallback serves a
        // Gemini head's one-shot requests. A chain of tool calls would return to that head with
        // a history it did not write, so the oracle refuses it there.
        let mut gemini = head.clone();
        gemini.protocol = Protocol::Gemini;
        fits("memory_dream", &gemini, &head).unwrap();
        assert!(fits("chat_agent", &gemini, &head).is_err());
        assert!(fits("plugin_agent_session", &gemini, &head).is_err());
        // text_json is asked for in the prompt, which every protocol carries.
        let mut plain = head.clone();
        plain.profile_binding.as_mut().unwrap().profile["structured_output_mode"] =
            json!("text_json");
        let mut messages = profile("messages", "messages-model", 4, 0.4);
        messages.protocol = Protocol::AnthropicMessages;
        fits("chat_agent", &plain, &messages).unwrap();
        fits("chat_agent", &plain, &responses).unwrap();
        // A head that builds its structured requests with tools needs a fallback with tools.
        let mut bare = profile("bare", "bare-model", 3, 0.4);
        bare.profile_binding.as_mut().unwrap().profile["capabilities"] = json!([]);
        assert!(fits("chat_agent", &head, &bare).is_err());
        let mut schema = head.clone();
        schema.profile_binding.as_mut().unwrap().profile["structured_output_mode"] =
            json!("json_schema");
        assert!(fits("chat_agent", &schema, &responses).is_err());
        responses.profile_binding.as_mut().unwrap().profile["capabilities"] =
            json!(["structured_output"]);
        fits("chat_agent", &schema, &responses).unwrap();
    }

    #[test]
    fn a_contract_frozen_before_chains_reads_and_hashes_the_same() {
        // Main's binding as be53e33 froze it, before a chain had a field to serialize.
        let frozen =
            include_str!("../../../tests/fixtures/CORE-065/binding-be53e33.json").trim_end();
        let cfg: Config = serde_json::from_str(frozen).unwrap();
        assert!(cfg.profile_binding.as_ref().unwrap().fallbacks.is_empty());
        assert_eq!(serde_json::to_string(&cfg).unwrap(), frozen);
        assert_eq!(
            cfg.contract(),
            "chat-v1:e6886aec2046cfe490ed4106c3c05b15c78f653cc9d974c211ac45c22c3f4a29"
        );
    }

    #[test]
    fn a_connect_timeout_is_kept_with_a_contract_and_is_no_part_of_it() {
        let plain = profile("head", "head-model", 1, 0.4);
        let timed = |seconds: f64| {
            let mut cfg = plain.clone();
            cfg.profile_binding.as_mut().unwrap().profile["connect_timeout_seconds"] =
                json!(seconds);
            cfg
        };
        assert_eq!(timed(3.0).contract(), plain.contract());
        let raw = serde_json::to_string(&timed(3.0)).unwrap();
        let read = Config::stored(&raw, &plain.contract()).unwrap();
        assert_eq!(serde_json::to_string(&read).unwrap(), raw);
        // One pinned while it was a part goes on under the contract it has.
        let whole = format!("chat-v1:{}", super::super::digest(raw.as_bytes()));
        assert_eq!(Config::stored(&raw, &whole).unwrap().contract(), whole);
        let other = raw.replace("head-model", "other-model");
        assert!(Config::stored(&other, &plain.contract()).is_err());
    }
}
