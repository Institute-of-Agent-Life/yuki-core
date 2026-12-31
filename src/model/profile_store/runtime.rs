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
        "thinking_budget_tokens":4096,"include_reasoning":null,"reasoning_format":null});
    match vendor.as_str() {
        "openai" | "azure_openai" => {
            options["token_field"] = json!("max_completion_tokens");
            options["replay_reasoning"] = json!(false);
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
                    "responses" => return Err("validation_error".into()),
                    "anthropic_messages" => (
                        &["reasoning", "thinking_budget_tokens"],
                        &["effort", "budget"],
                    ),
                    "gemini" => (
                        &["reasoning", "thinking_budget_tokens", "send_temperature"],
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

/// The protocol and address where a connection's own key searches the web (oracle vendor_policy.py). None where the
/// provider offers no search, or where the path of a gateway does not tell its place.
fn search_endpoint(provider: &str, protocol: &str, base: &str) -> Option<(&'static str, String)> {
    match protocol {
        "gemini" => return Some(("gemini", base.to_owned())),
        "anthropic_messages" => return Some(("anthropic_messages", base.to_owned())),
        "responses" if provider != "deepseek" => return Some(("responses", base.to_owned())),
        _ => {}
    }
    let mut address = reqwest::Url::parse(base).ok()?;
    if ["groq", "mistral", "siliconflow", "together", "fake"].contains(&provider)
        || !address.username().is_empty()
        || address.password().is_some()
        || address.query().is_some()
    {
        return None;
    }
    let place = address.path().trim_end_matches('/');
    let (known, protocol, path) = match provider {
        "deepseek" => (
            matches!(place, "" | "/v1"),
            "anthropic_messages",
            "/anthropic/v1",
        ),
        "zhipu" => (place == "/api/paas/v4", "responses", "/api/v1"),
        _ => return Some(("responses", base.to_owned())),
    };
    if !known {
        return None;
    }
    address.set_path(path);
    address.set_fragment(None);
    Some((protocol, address.to_string()))
}

/// The file as it runs: an Agent profile that names no search connection gets one with its own model and key
/// (oracle search_defaults.py). It is never written to the file.
fn with_search(catalog: &Catalog) -> Result<Catalog> {
    let (mut public, mut raw) = (catalog.public.clone(), catalog.raw.clone());
    for task in ["chat_agent", "plugin_agent_session"] {
        let Some(id) = catalog.public["routes"][task].as_str() else {
            continue;
        };
        let profile = public["profiles"][id].clone();
        if !profile.is_object()
            || profile["search_connection"].is_string()
            || public["search_connection"].is_string()
            || matches!(profile["search_mode"].as_str(), Some("native" | "disabled"))
        {
            continue;
        }
        let used = resolve(&profile)?;
        let text = |field: &str| used[field].as_str().unwrap_or_default();
        let provider = text("provider").to_ascii_lowercase();
        let protocol = used["protocol"].as_str().unwrap_or("chat_completions");
        let Some((protocol, base)) = search_endpoint(&provider, protocol, text("base_url")) else {
            continue;
        };
        let mut name = format!("{id}_search");
        let mut number = 2;
        while public["profiles"].get(&name).is_some() {
            name = format!("{id}_search_{number}");
            number += 1;
        }
        for document in [&mut public, &mut raw] {
            let mut search = document["profiles"][id].clone();
            let fields = search.as_object_mut().ok_or("validation_error")?;
            for field in [
                "wire_options",
                "search_mode",
                "search_connection",
                "thinking_mode",
                "reasoning_effort",
                "reasoning_effort_env",
                "base_url_env",
            ] {
                fields.remove(field);
            }
            fields.insert("protocol".into(), json!(protocol));
            fields.insert("base_url".into(), json!(base));
            fields.insert("thinking_enabled".into(), json!(false));
            fields.insert("capabilities".into(), json!(["native_web_search"]));
            document["profiles"][&name] = search;
        }
        public["profiles"][id]["search_connection"] = json!(name);
    }
    Ok(Catalog {
        original: catalog.original.clone(),
        public,
        raw,
        fallbacks: catalog.fallbacks.clone(),
    })
}

pub(super) fn compile(
    service: &Service,
    catalog: &Catalog,
    keys: &BTreeMap<String, String>,
) -> Result<BTreeMap<String, Config>> {
    validate_profiles(catalog)?;
    let derived;
    let catalog = if service.own_search && service.baseline.bridge_search {
        derived = with_search(catalog)?;
        &derived
    } else {
        catalog
    };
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
        } else if service.own_search {
            // Its provider offers no search, so the Agent is not told of one.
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
    let mode = profile(head)?["structured_output_mode"]
        .as_str()
        .unwrap_or("function_tool")
        .to_owned();
    let needed = match mode.as_str() {
        "function_tool" => Some("tools"),
        "json_schema" => Some("structured_output"),
        _ => None,
    };
    let offered = profile(fallback)?["capabilities"].clone();
    if needed.is_some_and(|needed| {
        !offered
            .as_array()
            .is_some_and(|caps| caps.iter().any(|cap| cap == needed))
    }) || mode == "text_json" && fallback.protocol.is_messages()
    {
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
    let selected = main
        .profile_binding
        .as_ref()
        .and_then(|b| b.search_profile.as_deref());
    if let Some(selected) = selected {
        let policy = baseline
            .connection
            .as_ref()
            .ok_or("independent_search_policy_unavailable")?;
        let mut profile = project(policy, selected)?;
        profile.native_web_search = true;
        profile.gemini_mixed_tools = false;
        let binding = profile
            .profile_binding
            .as_ref()
            .ok_or("search_profile_unavailable")?;
        if !binding.profile["capabilities"]
            .as_array()
            .is_some_and(|caps| caps.iter().any(|c| c == "native_web_search"))
        {
            return Err("search_profile_capability_unavailable".into());
        }
        cfg.connection_id = Some(binding.id.clone());
        cfg.credential_namespace = Some(binding.credential_hash.clone());
        ready(store, &mut profile)?;
        cfg.connection = Some(profile);
        cfg.validate()?;
    } else if cfg.connection_id.as_deref() == Some(crate::model::search::FROM_MODELS) {
        return Err("search_profile_unavailable".into());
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
    sqlx::query("INSERT INTO core_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING")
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
    fn an_agent_searches_with_its_own_model_where_its_provider_does() {
        for (provider, protocol, base, wanted) in [
            (
                "deepseek",
                "responses",
                "https://api.deepseek.com/v1",
                Some((
                    "anthropic_messages",
                    "https://api.deepseek.com/anthropic/v1",
                )),
            ),
            (
                "deepseek",
                "chat_completions",
                "https://api.deepseek.com/v1",
                Some((
                    "anthropic_messages",
                    "https://api.deepseek.com/anthropic/v1",
                )),
            ),
            (
                "gemini",
                "gemini",
                "https://gemini.example/v1beta",
                Some(("gemini", "https://gemini.example/v1beta")),
            ),
            (
                "zhipu",
                "chat_completions",
                "https://open.bigmodel.cn/api/paas/v4",
                Some(("responses", "https://open.bigmodel.cn/api/v1")),
            ),
            (
                "qwen",
                "chat_completions",
                "https://a.example/v1",
                Some(("responses", "https://a.example/v1")),
            ),
            ("zhipu", "chat_completions", "https://a.example/v1", None),
            ("groq", "chat_completions", "https://a.example/v1", None),
        ] {
            let text = format!(
                "schema_version = 3\n[profiles.agent]\nprovider = \"{provider}\"\nprotocol = \"{protocol}\"\nbase_url = \"{base}\"\nmodel = \"m\"\napi_key_env = \"KEY\"\ntimeout_seconds = 600.0\nmax_retries = 2\ndefault_temperature = 0.7\ndefault_max_output_tokens = 32768\nthinking_mode = \"enabled\"\nsearch_mode = \"bridge\"\ncapabilities = [\"tools\"]\n[routes]\nchat_agent = \"agent\"\nmemory_self_reflection = \"agent\"\nmemory_dream = \"agent\"\nplugin_agent_session = \"agent\"\n"
            );
            let catalog = Catalog::parse(&text).unwrap();
            let derived = with_search(&catalog).unwrap();
            assert_eq!(derived.original.to_string(), text);
            let agent = &derived.public["profiles"]["agent"];
            let Some((protocol, base)) = wanted else {
                assert_eq!(derived.public, catalog.public);
                continue;
            };
            assert_eq!(agent["search_connection"], "agent_search");
            assert_eq!(
                agent["protocol"],
                catalog.public["profiles"]["agent"]["protocol"]
            );
            let search = &derived.public["profiles"]["agent_search"];
            assert_eq!(search["protocol"], protocol, "{provider}");
            assert_eq!(search["base_url"], base, "{provider}");
            assert_eq!(search["model"], "m");
            assert_eq!(search["api_key_env"], "KEY");
            assert_eq!(search["capabilities"], json!(["native_web_search"]));
            assert!(search.get("search_mode").is_none() && search.get("thinking_mode").is_none());
        }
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
        // Messages has no plain JSON format: a text_json head cannot fall back to it.
        let mut plain = head.clone();
        plain.profile_binding.as_mut().unwrap().profile["structured_output_mode"] =
            json!("text_json");
        let mut messages = profile("messages", "messages-model", 4, 0.4);
        messages.protocol = Protocol::AnthropicMessages;
        assert!(fits("chat_agent", &plain, &messages).is_err());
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
}
