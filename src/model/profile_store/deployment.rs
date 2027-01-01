//! What a deployment needs from the model settings before a Host runs: a 4.2.1 model file in the
//! form this Host reads, and one request that shows whether a chosen model answers.
use super::{
    Service,
    catalog::{self, Catalog},
    files, runtime,
};
use crate::{
    Result,
    model::{attempt, chain},
    runtime::main::Config,
};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::path::Path;
use toml_edit::{DocumentMut, Item};

/// The runtime policy a model file is compiled against. The file replaces the protocol, address,
/// model and output limit.
const BASELINE: &str = r#"
endpoint = "http://127.0.0.1:9/v1/chat/completions"
model = "model-profiles"
name = "Yuki"
merge_ms = 450
root_slots = 64
max_input_units = 4000000
max_output = 32768
allow_remote = true
"#;
/// Tasks 4.2.1 deleted and this Host still routes, and the 4.2.1 task whose profile each takes.
const RETIRED: [(&str, &str); 2] = [
    ("memory_extraction", "memory_self_reflection"),
    ("utility_structured", "memory_dream"),
];
/// A task 4.2.1 deleted that this Host does not route either.
const COMPACTION: &str = "conversation_compaction";
/// The one 4.2.1 task this Host has no counterpart for.
const DRAWING: &str = "image_generation";
/// 4.2.1 capabilities whose names this Host's profile schema refuses.
const UNSUPPORTED: [&str; 2] = ["video_input", "prompt_cache_breakpoints"];

pub(crate) struct Converted {
    pub configuration: Vec<u8>,
    pub secrets: Option<Vec<u8>>,
    /// Settings of the source that the converted file does not have.
    pub left_out: Vec<String>,
    /// Of the source file and its secrets.
    pub revision: u64,
}

impl Converted {
    /// What says whether two conversions are one: the source with its keys, and both files as they are written.
    pub(crate) fn mark(&self) -> Value {
        json!({"revision":self.revision,"configuration":digest(&self.configuration),
            "secrets":self.secrets.as_deref().map(digest)})
    }

    /// Whether it may be installed in `directory`: the source is what was converted, no model file is
    /// there yet, and secrets that are there are the ones an interrupted run left. Any others would
    /// count for the converted file, or be lost to it.
    pub(crate) fn fits(&self, source: &Path, directory: &Path) -> Result<()> {
        let open =
            |path: &Path| Service::open(Path::new("."), path, None, toml::from_str(BASELINE)?);
        let service = open(source)?;
        if files::Bundle::read(&service.root, &service.filename)?.revision != self.revision {
            return Err(crate::refused(
                "the model file changed while it was converted; run this again",
            ));
        }
        if !directory.try_exists()? {
            return Ok(());
        }
        let service = open(&directory.join(&service.filename))?;
        let stands = |bundle: &files::Bundle| {
            bundle.configuration.is_none()
                && bundle
                    .secrets
                    .as_ref()
                    .is_none_or(|found| Some(&found.data) == self.secrets.as_ref())
        };
        if files::Bundle::read(&service.root, &service.filename).is_ok_and(|bundle| stands(&bundle))
        {
            Ok(())
        } else {
            Err(crate::refused(format!(
                "webui-config/yuki-core already has another {SECRETS} or model file; it was kept. Move it away and run this again"
            )))
        }
    }
}

pub(crate) fn digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

/// Whether a model file is one of 4.2.1's: it routes the Agent, but not every task this Host adds.
/// A file that says neither is left to the Host's own check.
pub(crate) fn needed(source: &Path) -> bool {
    let routes = std::fs::read_to_string(source)
        .ok()
        .and_then(|text| text.parse::<DocumentMut>().ok())
        .and_then(|mut document| document.remove("routes"));
    let has = |task: &str| {
        routes
            .as_ref()
            .and_then(|routes| routes.get(task))
            .is_some_and(Item::is_str)
    };
    has("chat_agent") && RETIRED.iter().any(|(task, _)| !has(task))
}

/// 4.2.1 ignores the deleted tasks' routes and chains, however real the profiles they name, so none is
/// carried over: a model the operator gave up is not called again.
pub(super) fn rewrite(text: &str) -> Result<(String, Vec<String>)> {
    let mut document: DocumentMut = text
        .parse()
        .map_err(|_| crate::refused("it is not valid TOML"))?;
    let mut left_out = Vec::new();
    // 4.2.1 ignores this section too.
    document.remove("semantic_observation");
    let profiles = document
        .get_mut("profiles")
        .and_then(Item::as_table_like_mut)
        .ok_or_else(|| crate::refused("it has no profiles"))?;
    for (name, profile) in profiles.iter_mut() {
        let name = name.get().to_owned();
        let profile = profile
            .as_table_like_mut()
            .ok_or_else(|| crate::refused("one of its profiles is not a table"))?;
        if profile
            .get("oauth_account")
            .and_then(Item::as_str)
            .is_some_and(|account| !account.is_empty())
        {
            return Err(crate::refused(format!(
                "profile {name} signs in with a ChatGPT plan account (oauth_account), which this version cannot use"
            )));
        }
        if let Some(capabilities) = profile.get_mut("capabilities").and_then(Item::as_array_mut) {
            for unsupported in UNSUPPORTED {
                let before = capabilities.len();
                capabilities.retain(|value| value.as_str() != Some(unsupported));
                if capabilities.len() != before {
                    left_out.push(format!("capability {unsupported} of model profile {name}"));
                }
            }
        }
    }
    let routes = document
        .get_mut("routes")
        .and_then(Item::as_table_like_mut)
        .ok_or_else(|| crate::refused("it has no routes"))?;
    for (retired, heir) in RETIRED {
        let profile = routes
            .get(heir)
            .and_then(Item::as_str)
            .ok_or_else(|| crate::refused(format!("it has no {heir} route")))?
            .to_owned();
        routes.insert(retired, toml_edit::value(profile));
    }
    routes.remove(COMPACTION);
    if routes.remove(DRAWING).is_some() {
        left_out.push(format!("model route {DRAWING}"));
    }
    if let Some(chains) = document
        .get_mut("fallbacks")
        .and_then(Item::as_table_like_mut)
    {
        for task in [RETIRED[0].0, RETIRED[1].0, COMPACTION, DRAWING] {
            chains.remove(task);
        }
    }
    Ok((document.to_string(), left_out))
}

/// Read a 4.2.1 model file and its secrets, change neither, and give them in the form this Host
/// opens. The result is compiled with the present environment, as a start does it.
pub(crate) fn convert(source: &Path) -> Result<Converted> {
    let service = Service::open(Path::new("."), source, None, toml::from_str(BASELINE)?)?;
    let bundle = files::Bundle::read(&service.root, &service.filename)?;
    let original = bundle
        .configuration
        .as_ref()
        .ok_or_else(|| crate::refused("it is missing"))?;
    let (text, left_out) = rewrite(
        std::str::from_utf8(&original.data).map_err(|_| crate::refused("it is not UTF-8 text"))?,
    )?;
    runtime::compile(&service, &Catalog::parse(&text)?, &bundle.keys)?;
    Ok(Converted {
        configuration: text.into_bytes(),
        secrets: bundle.secrets.map(|secrets| secrets.data),
        left_out,
        revision: bundle.revision,
    })
}

/// Compile a model file already in this Host's form.
pub(crate) fn verify(path: &Path) -> Result<()> {
    let service = Service::open(Path::new("."), path, None, toml::from_str(BASELINE)?)?;
    let bundle = files::Bundle::read(&service.root, &service.filename)?;
    let original = bundle
        .configuration
        .as_ref()
        .ok_or_else(|| crate::refused("it is missing"))?;
    let text =
        std::str::from_utf8(&original.data).map_err(|_| crate::refused("it is not UTF-8 text"))?;
    runtime::compile(&service, &Catalog::parse(text)?, &bundle.keys)?;
    Ok(())
}

pub(crate) const SECRETS: &str = files::SECRET_FILE;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Draft {
    protocol: String,
    provider: String,
    base_url: String,
    #[serde(default)]
    api_key: String,
    model: String,
}

fn draft(input: &str) -> Result<Config> {
    // The parser's message may quote the key.
    let draft: Draft = serde_json::from_str(input).map_err(|_| "invalid model connection")?;
    let alias = if draft.api_key.is_empty() {
        ""
    } else {
        "LLM_API_KEY"
    };
    let public = json!({"profiles":{"setup":{"provider":draft.provider,"protocol":draft.protocol,
        "base_url":draft.base_url,"api_key_env":alias,"model":draft.model,"timeout_seconds":60.0,
        "max_retries":0,"default_temperature":0.7,"default_max_output_tokens":32768,
        "capabilities":[]}}});
    let keys = (!alias.is_empty())
        .then(|| (alias.to_owned(), draft.api_key))
        .into_iter()
        .collect();
    let catalog = catalog::Catalog {
        original: DocumentMut::new(),
        raw: public.clone(),
        public,
        fallbacks: Default::default(),
    };
    runtime::validate_profiles(&catalog)?;
    let nowhere = std::env::temp_dir().join("model_profiles.toml");
    let service = Service::open(Path::new("."), &nowhere, None, toml::from_str(BASELINE)?)?;
    runtime::compile_connection(&service, &catalog, &keys, "setup", false)
}

/// What stands in the way: which of the files, and which part of it.
type Fault = (&'static str, String);

/// Read a prepared deployment as a start would, with this process's environment, and hold its Agent model
/// against the connection the installer was given. The files count together: saved secrets outrank the
/// environment, and the environment outranks yuki.toml.
fn settled(data: &Path, input: &str) -> std::result::Result<(), Fault> {
    let at = |file: &'static str, field: &str| (file, field.to_owned());
    let wanted = draft(input).map_err(|_| at("answers", "connection"))?;
    crate::settings::load().map_err(|error| {
        let text = error.to_string();
        let name = text.split(' ').next().unwrap_or_default();
        let known = !name.is_empty()
            && name
                .bytes()
                .all(|b| b.is_ascii_uppercase() || b"_0123456789".contains(&b));
        at("environment", if known { name } else { "value" })
    })?;
    let named: toml::Value = std::fs::read_to_string(data.join("yuki.toml"))
        .ok()
        .and_then(|text| toml::from_str(&text).ok())
        .ok_or_else(|| at("settings", "content"))?;
    let same = |field: &str, variable: &str| {
        let file = named.get(field).and_then(toml::Value::as_str)?;
        let file = data.join(file).canonicalize().ok()?;
        let used = std::env::var_os(variable)?;
        (std::path::absolute(used).ok()?.canonicalize().ok()? == file).then_some(file)
    };
    let models = same("model_profiles_file", "MODEL_PROFILES_FILE")
        .ok_or_else(|| at("settings", "model_profiles_file"))?;
    let operators = same("operator_registry_file", "CONTROL_OPERATORS_FILE")
        .ok_or_else(|| at("settings", "operator_registry_file"))?;
    crate::operator::config::check(&operators).map_err(|_| at("operators", "content"))?;
    let mut config = crate::config::Config::read(data).map_err(|_| at("settings", "content"))?;
    let baseline = config.main.clone().ok_or_else(|| at("settings", "main"))?;
    if config.extraction.is_none() {
        return Err(at("settings", "extraction"));
    }
    let mut service = Service::open(data, &models, Some(&operators), baseline)
        .map_err(|_| at("models", "content"))?;
    let saved = service
        .root
        .private_snapshot_optional(files::SECRET_FILE)
        .and_then(|saved| files::keys(saved.as_ref().map(|saved| saved.data.as_slice())))
        .map_err(|_| at("secrets", "content"))?;
    let bundle = files::Bundle::read(&service.root, &service.filename)
        .map_err(|_| at("models", "content"))?;
    let catalog = bundle
        .configuration
        .as_ref()
        .and_then(|file| std::str::from_utf8(&file.data).ok())
        .and_then(|text| Catalog::parse(text).ok())
        .ok_or_else(|| at("models", "content"))?;
    std::sync::Arc::get_mut(&mut service)
        .ok_or_else(|| at("models", "connections"))?
        .configure_connections(&mut config, false)
        .map_err(|_| at("models", "connections"))?;
    let routes = runtime::compile(&service, &catalog, &saved).map_err(|error| {
        at(
            "models",
            match error.to_string().as_str() {
                "profile_environment_unavailable" => "base_url_env/model_env",
                _ => "profiles",
            },
        )
    })?;
    let agent = routes
        .get("chat_agent")
        .ok_or_else(|| at("models", "routes.chat_agent"))?;
    if agent.credentials.as_ref().is_some_and(|held| held.missing) {
        return Err(at("models", "api_key_env"));
    }
    let field = |config: &Config, name: &str| {
        config
            .profile_binding
            .as_ref()
            .map(|binding| binding.profile[name].clone())
    };
    for name in ["protocol", "provider"] {
        if field(agent, name) != field(&wanted, name) {
            return Err(at("models", name));
        }
    }
    if agent.model != wanted.model {
        return Err(at("models", "model"));
    }
    if agent.endpoint != wanted.endpoint {
        return Err(at("models", "base_url"));
    }
    let key = |config: &Config| {
        config
            .credentials
            .as_ref()
            .and_then(|credentials| credentials.key.clone())
    };
    if key(agent) != key(&wanted) {
        let alias = field(agent, "api_key_env");
        let stored = alias
            .as_ref()
            .and_then(Value::as_str)
            .is_some_and(|alias| saved.contains_key(alias));
        return Err(at(if stored { "secrets" } else { "models" }, "api_key"));
    }
    Ok(())
}

/// The report names a file and a field, never what either holds.
pub(crate) fn examine(data: &Path, input: &str) -> Value {
    match settled(data, input) {
        Ok(()) => json!({"ok":true}),
        Err((file, field)) => json!({"ok":false,"file":file,"field":field}),
    }
}

/// Upstream's name for a refused or failed request.
fn refused(status: u16, bytes: &[u8]) -> Option<&'static str> {
    if (200..300).contains(&status) {
        return None;
    }
    let class = attempt::refusal(i64::from(status), &String::from_utf8_lossy(bytes)).0;
    Some(match (status, class) {
        (408 | 504, _) => "LLMTimeoutError",
        (404, _) => "LLMModelUnavailableError",
        (_, "model_unavailable") => "LLMModelUnavailableError",
        (_, "authentication") => "LLMAuthenticationError",
        (_, "quota_exhausted") => "LLMQuotaExhaustedError",
        (_, "rate_limited") => "LLMRateLimitError",
        (_, "unavailable") => "LLMUnavailableError",
        _ => "LLMInvalidRequestError",
    })
}

async fn ask(input: &str) -> std::result::Result<(bool, Value), &'static str> {
    let cfg = draft(input).map_err(|_| "LLMConfigurationError")?;
    let client = crate::https::client()
        .map_err(|_| "LLMConfigurationError")?
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .connect_timeout(chain::CONNECT_TIMEOUT)
        .build()
        .map_err(|_| "LLMConfigurationError")?;
    let body = cfg
        .protocol
        .request(
            json!({"model":cfg.model,"max_tokens":cfg.max_output,
            "messages":[{"role":"user","content":"Reply OK."}],"stream":false}),
            &cfg,
            None,
        )
        .map_err(|_| "LLMConfigurationError")?;
    let (status, bytes, complete) = match chain::send(&client, &cfg, &body.to_string()).await {
        chain::Exchange::Answer {
            status,
            bytes,
            complete,
            ..
        } => (status, bytes, complete),
        chain::Exchange::NotSent(_, error) | chain::Exchange::Unknown(error) => {
            let late = error
                .downcast_ref::<reqwest::Error>()
                .is_some_and(reqwest::Error::is_timeout);
            return Err(if late {
                "LLMTimeoutError"
            } else {
                "LLMUnavailableError"
            });
        }
    };
    if let Some(error) = refused(status, &bytes) {
        return Err(error);
    }
    if !complete {
        return Err("LLMIncompleteResponseError");
    }
    let raw = std::str::from_utf8(&bytes).map_err(|_| "LLMInvalidResponseError")?;
    let turn = cfg
        .protocol
        .decode(raw, None, &cfg, &body)
        .map_err(|_| "LLMInvalidResponseError")?;
    let text = if cfg.protocol.is_chat() {
        &turn.result["content"]
    } else {
        &turn.result["text"]
    };
    let answered = text.as_str().is_some_and(|text| !text.trim().is_empty());
    Ok((answered, cfg.protocol.usage(raw)["total"].clone()))
}

/// One text request to the model an operator chose, and upstream's report of it. The report holds
/// neither the key nor what the provider said.
pub(crate) async fn check(input: &str) -> Value {
    let (answered, tokens, error) = match ask(input).await {
        Ok((answered, tokens)) => (answered, tokens, None),
        Err(error) => (false, Value::Null, Some(error)),
    };
    json!({"answered":answered,"total_tokens":tokens,"error":error,
        "untested":["tools","image_input","video_input","embedding","asr"]})
}

#[cfg(test)]
mod tests {
    use super::*;

    /// What upstream 4.2.1's setup writes, with its background profile.
    const FOUR: &str = r#"schema_version = 3

# Generated by yuki setup. Secrets remain in .env.
[profiles.primary_agent]
provider = "openai_compatible"
protocol = "chat_completions"
base_url = "http://127.0.0.1:12001/v1"
api_key_env = ""
model = "main"
timeout_seconds = 600.0
max_retries = 2
default_temperature = 0.7
default_max_output_tokens = 32768
capabilities = ["tools", "video_input"]

[profiles.background_tasks]
provider = "openai_compatible"
protocol = "chat_completions"
base_url = "http://127.0.0.1:12001/v1"
api_key_env = ""
model = "small"
timeout_seconds = 600.0
max_retries = 1
default_temperature = 0.1
default_max_output_tokens = 8192
structured_output_mode = "text_json"
capabilities = []

[routes]
chat_agent = "primary_agent"
memory_self_reflection = "background_tasks" # mine
memory_dream = "background_tasks"
plugin_agent_session = "primary_agent"
"#;

    #[test]
    fn a_file_with_four_routes_gains_the_two_this_host_needs() {
        assert!(Catalog::parse(FOUR).is_err());
        let (text, left_out) = rewrite(FOUR).unwrap();
        let routes = Catalog::parse(&text).unwrap().public["routes"].clone();
        assert_eq!(routes["memory_extraction"], "background_tasks");
        assert_eq!(routes["utility_structured"], "background_tasks");
        assert_eq!(routes["chat_agent"], "primary_agent");
        assert!(text.contains("# mine") && text.contains("# Generated by yuki setup."));
        assert_eq!(
            left_out,
            ["capability video_input of model profile primary_agent"]
        );
        // A file already converted stays as it is.
        assert_eq!(rewrite(&text).unwrap(), (text, Vec::new()));
    }

    #[test]
    fn what_4_2_1_ignored_or_only_it_can_do_is_dropped_and_named() {
        let old = FOUR
            .replace(
                "[routes]\n",
                "[routes]\nmemory_extraction = \"gone\"\nimage_generation = \"primary_agent\"\n",
            )
            .replace(", \"video_input\"", "")
            + "\n[fallbacks]\nmemory_extraction = [\"gone\"]\nimage_generation = [\"background_tasks\"]\nmemory_dream = [\"primary_agent\"]\n";
        let (text, left_out) = rewrite(&old).unwrap();
        let catalog = Catalog::parse(&text).unwrap();
        assert_eq!(
            catalog.public["routes"]["memory_extraction"],
            "background_tasks"
        );
        assert_eq!(
            catalog.fallbacks.keys().collect::<Vec<_>>(),
            ["memory_dream"]
        );
        assert_eq!(left_out, ["model route image_generation"]);
    }

    #[test]
    fn a_deleted_task_is_not_routed_to_the_model_it_once_had() {
        let old = FOUR.replace(
            "[routes]\n",
            "[routes]\nmemory_extraction = \"primary_agent\"\nutility_structured = \"primary_agent\"\nconversation_compaction = \"primary_agent\"\n",
        ) + "\n[fallbacks]\nmemory_extraction = [\"primary_agent\"]\nconversation_compaction = [\"primary_agent\"]\nmemory_dream = [\"primary_agent\"]\n";
        let (text, _) = rewrite(&old).unwrap();
        let catalog = Catalog::parse(&text).unwrap();
        for task in ["memory_extraction", "utility_structured"] {
            assert_eq!(catalog.public["routes"][task], "background_tasks");
        }
        assert!(!text.contains("conversation_compaction"));
        assert_eq!(
            catalog.fallbacks.keys().collect::<Vec<_>>(),
            ["memory_dream"]
        );
    }

    fn folder(name: &str) -> std::path::PathBuf {
        let folder = std::env::temp_dir().join(format!("yuki-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&folder);
        std::fs::create_dir_all(&folder).unwrap();
        folder
    }

    fn private(path: &Path, text: &str) {
        std::fs::write(path, text).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600)).unwrap();
        }
    }

    #[test]
    fn only_a_parsed_file_without_this_hosts_routes_needs_its_new_form() {
        let folder = folder("model-form");
        let source = folder.join("model_profiles.toml");
        let (six, _) = rewrite(FOUR).unwrap();
        let commented = FOUR.replace("[routes]", "# memory_extraction = 1\n[routes]");
        let inline = "routes = { chat_agent = \"a\" }\n";
        for (text, expected) in [
            (FOUR, true),
            (&commented, true),
            (inline, true),
            (&six, false),
            ("schema_version = 3\n", false),
            ("note = \"\"\"\nchat_agent = 1\n\"\"\"\n", false),
            ("chat_agent = ", false),
        ] {
            std::fs::write(&source, text).unwrap();
            assert_eq!(needed(&source), expected, "{text}");
        }
        std::fs::remove_file(&source).unwrap();
        assert!(!needed(&source));
        std::fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn secrets_that_are_not_the_source_s_stop_an_upgrade() {
        let folder = folder("model-secrets");
        let (source, target) = (folder.join("model_profiles.toml"), folder.join("yuki-core"));
        std::fs::write(&source, FOUR).unwrap();
        let converted = convert(&source).unwrap();
        converted.fits(&source, &target).unwrap();
        std::fs::create_dir(&target).unwrap();
        converted.fits(&source, &target).unwrap();
        // The source has none, so one that is there would be used in its place.
        let old = r#"{"version":1,"keys":{"OLD":"private-word"}}"#;
        private(&target.join(SECRETS), old);
        let error = converted.fits(&source, &target).unwrap_err().to_string();
        assert!(error.contains(SECRETS) && !error.contains("private-word"));
        assert_eq!(std::fs::read_to_string(target.join(SECRETS)).unwrap(), old);
        // What an interrupted run left is the source's own.
        private(&folder.join(SECRETS), old);
        assert!(
            converted.fits(&source, &target).is_err(),
            "the source changed"
        );
        let converted = convert(&source).unwrap();
        converted.fits(&source, &target).unwrap();
        std::fs::write(target.join("model_profiles.toml"), "").unwrap();
        assert!(converted.fits(&source, &target).is_err());
        std::fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn a_header_in_the_wrong_form_is_refused_without_its_text() {
        let folder = folder("model-headers");
        let source = folder.join("model_profiles.toml");
        let wrong = FOUR.replace(
            "model = \"main\"",
            "model = \"main\"\nheaders = \"private-word\"",
        );
        std::fs::write(&source, wrong).unwrap();
        let error = convert(&source).err().unwrap();
        assert!(!error.to_string().contains("private-word"), "{error}");
        std::fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn a_file_that_cannot_be_carried_over_is_refused_by_its_reason() {
        for (from, to, reason) in [
            ("schema_version = 3", "schema_version = [", "TOML"),
            (
                "api_key_env = \"\"\nmodel = \"small\"",
                "oauth_account = \"me\"\nmodel = \"small\"",
                "background_tasks signs in",
            ),
            ("memory_dream = \"background_tasks\"", "", "memory_dream"),
        ] {
            let error = rewrite(&FOUR.replace(from, to)).unwrap_err().to_string();
            assert!(error.contains(reason), "{error}");
        }
    }

    #[tokio::test]
    async fn a_connection_that_cannot_be_checked_reports_no_submitted_value() {
        for input in [
            "{",
            r#"{"protocol":"private-word","provider":"openai","base_url":"http://127.0.0.1:9","model":"m"}"#,
            r#"{"protocol":"responses","provider":"openai","base_url":"http://private-word@h/","model":"m"}"#,
        ] {
            let report = check(input).await;
            assert_eq!(report["error"], "LLMConfigurationError");
            assert_eq!(report["answered"], false);
            assert!(!report.to_string().contains("private-word"));
        }
    }
}
