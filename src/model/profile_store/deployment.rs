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
use std::{collections::BTreeSet, path::Path};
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
/// The one 4.2.1 task this Host has no counterpart for.
const DRAWING: &str = "image_generation";
/// 4.2.1 capabilities whose names this Host's profile schema refuses.
const UNSUPPORTED: [&str; 2] = ["video_input", "prompt_cache_breakpoints"];

pub(crate) struct Converted {
    pub configuration: Vec<u8>,
    pub secrets: Option<Vec<u8>>,
    /// Settings of the source that the converted file does not have.
    pub left_out: Vec<String>,
}

fn rewrite(text: &str) -> Result<(String, Vec<String>)> {
    let mut document: DocumentMut = text.parse().map_err(|_| "it is not valid TOML")?;
    let mut left_out = Vec::new();
    // 4.2.1 ignores this section too.
    document.remove("semantic_observation");
    let mut names = BTreeSet::new();
    let profiles = document
        .get_mut("profiles")
        .and_then(Item::as_table_like_mut)
        .ok_or("it has no profiles")?;
    for (name, profile) in profiles.iter_mut() {
        let name = name.get().to_owned();
        let profile = profile
            .as_table_like_mut()
            .ok_or("one of its profiles is not a table")?;
        if profile
            .get("oauth_account")
            .and_then(Item::as_str)
            .is_some_and(|account| !account.is_empty())
        {
            return Err(
                format!("profile {name} signs in with a ChatGPT plan account (oauth_account), which this version cannot use").into(),
            );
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
        names.insert(name);
    }
    let routes = document
        .get_mut("routes")
        .and_then(Item::as_table_like_mut)
        .ok_or("it has no routes")?;
    let mut replaced = vec![DRAWING];
    for (retired, heir) in RETIRED {
        let known = routes
            .get(retired)
            .and_then(Item::as_str)
            .is_some_and(|profile| names.contains(profile));
        if !known {
            let profile = routes
                .get(heir)
                .and_then(Item::as_str)
                .ok_or_else(|| format!("it has no {heir} route"))?
                .to_owned();
            routes.insert(retired, toml_edit::value(profile));
            replaced.push(retired);
        }
    }
    if routes.remove(DRAWING).is_some() {
        left_out.push(format!("model route {DRAWING}"));
    }
    // 4.2.1 ignored the chain of a task it had deleted; the profile put there now has none.
    if let Some(chains) = document
        .get_mut("fallbacks")
        .and_then(Item::as_table_like_mut)
    {
        for task in replaced {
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
    let original = bundle.configuration.as_ref().ok_or("it is missing")?;
    let (text, left_out) =
        rewrite(std::str::from_utf8(&original.data).map_err(|_| "it is not UTF-8 text")?)?;
    runtime::compile(&service, &Catalog::parse(&text)?, &bundle.keys)?;
    Ok(Converted {
        configuration: text.into_bytes(),
        secrets: bundle.secrets.map(|secrets| secrets.data),
        left_out,
    })
}

/// Compile a model file already in this Host's form.
pub(crate) fn verify(path: &Path) -> Result<()> {
    let service = Service::open(Path::new("."), path, None, toml::from_str(BASELINE)?)?;
    let bundle = files::Bundle::read(&service.root, &service.filename)?;
    let original = bundle.configuration.as_ref().ok_or("it is missing")?;
    let text = std::str::from_utf8(&original.data).map_err(|_| "it is not UTF-8 text")?;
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
    runtime::validate_profiles(&catalog, &keys)?;
    let nowhere = std::env::temp_dir().join("model_profiles.toml");
    let service = Service::open(Path::new("."), &nowhere, None, toml::from_str(BASELINE)?)?;
    runtime::compile_connection(&service, &catalog, &keys, "setup", false)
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
        (_, "authentication") => "LLMAuthenticationError",
        (_, "quota_exhausted") => "LLMQuotaExhaustedError",
        (_, "rate_limited") => "LLMRateLimitError",
        (_, "unavailable") => "LLMUnavailableError",
        _ => "LLMInvalidRequestError",
    })
}

async fn ask(input: &str) -> std::result::Result<(bool, Value), &'static str> {
    let cfg = draft(input).map_err(|_| "LLMConfigurationError")?;
    let client = reqwest::Client::builder()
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
