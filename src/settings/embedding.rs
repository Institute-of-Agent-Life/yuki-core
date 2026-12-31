//! The memory embedding connection and its worker.
use super::{Env, Family, Unsupported};
use crate::{
    Result,
    config::Config,
    memory::embedding::{
        Mode,
        profile::{Dialect, Profile},
    },
};
use std::{path::Path, sync::Arc, time::Duration};

const KEY: &str = "MEMORY_EMBEDDING_API_KEY";
/// What a deployment may have in its environment without a connection to use it with.
const CONNECTION: [Unsupported; 5] = [
    Unsupported("MEMORY_EMBEDDING_PROVIDER", &["qwen_dashscope"]),
    Unsupported("MEMORY_EMBEDDING_MODEL", &["qwen3.7-text-embedding"]),
    Unsupported("MEMORY_EMBEDDING_DIMENSIONS", &["1024"]),
    Unsupported("MEMORY_EMBEDDING_DOCUMENT_TEMPLATE_VERSION", &["2"]),
    Unsupported(
        "MEMORY_EMBEDDING_QUERY_INSTRUCT",
        &["Retrieve personal memory facts relevant to the conversational query."],
    ),
];

/// Texts the worker claims at once.
const CLAIM: usize = 100;

pub(crate) struct Settings {
    enabled: Option<bool>,
    connection: Option<Connection>,
    idle: Vec<&'static str>,
    max_characters: Option<usize>,
    claim_limit: Option<usize>,
    pub(crate) request_timeout: Duration,
    /// Off, no memory is embedded. A search still asks for its own query's vector.
    pub(crate) worker: bool,
    pub(crate) worker_interval: Duration,
    /// Whole seconds before a refusal that proves no work was done is asked again.
    pub(crate) retry_seconds: i64,
    /// Requests under way at once.
    pub(crate) http_concurrency: Option<usize>,
    pub(crate) cache_seconds: i64,
    pub(crate) cache_entries: i64,
}

/// Upstream uses the environment's connection only once it has both an address and a key.
struct Connection {
    base_url: String,
    key: Arc<String>,
    provider: Option<Dialect>,
    model: Option<String>,
    dimensions: Option<usize>,
    template_version: Option<u8>,
    query_instruction: Option<String>,
}

fn seconds(env: &Env, name: &str) -> Result<Option<f64>> {
    env.number(name, "above 0 and at most 1000000000", |seconds| {
        seconds > 0.0 && seconds <= 1e9
    })
}

fn duration(env: &Env, name: &str, unset: Duration) -> Result<Duration> {
    // A timer needs at least a millisecond.
    Ok(seconds(env, name)?.map_or(unset, |seconds| {
        Duration::from_secs_f64(seconds).max(Duration::from_millis(1))
    }))
}

impl Connection {
    fn read(env: &Env) -> Result<Option<Self>> {
        let provider = match env.text("MEMORY_EMBEDDING_PROVIDER")?.as_deref() {
            None => None,
            Some("qwen_dashscope") => Some(Dialect::QwenDashscope),
            Some("openai_compatible") => Some(Dialect::OpenaiCompatible),
            Some(_) => {
                return Err(crate::refused(
                    "MEMORY_EMBEDDING_PROVIDER must be qwen_dashscope or openai_compatible",
                ));
            }
        };
        let dimensions = env
            .integer("MEMORY_EMBEDDING_DIMENSIONS", 1..=8192)?
            .map(usize::try_from)
            .transpose()?;
        let template_version = env
            .integer("MEMORY_EMBEDDING_DOCUMENT_TEMPLATE_VERSION", 1..=2)?
            .map(u8::try_from)
            .transpose()?;
        let (Some(base_url), Some(key)) = (env.text("MEMORY_EMBEDDING_BASE_URL")?, env.text(KEY)?)
        else {
            return Ok(None);
        };
        Ok(Some(Self {
            base_url,
            key: Arc::new(key),
            provider,
            model: env.text("MEMORY_EMBEDDING_MODEL")?,
            dimensions,
            template_version,
            query_instruction: env.text("MEMORY_EMBEDDING_QUERY_INSTRUCT")?,
        }))
    }
    fn apply(&self, profile: &mut Profile) {
        profile.base_url.clone_from(&self.base_url);
        profile.key_env = Some(KEY.into());
        profile.credential = Some(self.key.clone());
        profile.credential_hash = None;
        if let Some(provider) = self.provider {
            profile.provider = provider;
        }
        if let Some(model) = &self.model {
            profile.model.clone_from(model);
        }
        if let Some(dimensions) = self.dimensions {
            profile.dimensions = dimensions;
        }
        if let Some(version) = self.template_version {
            profile.template_version = version;
        }
        if let Some(instruction) = &self.query_instruction {
            profile.query_instruction.clone_from(instruction);
        }
    }
}

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] =
        &[Unsupported("MEMORY_EMBEDDING_OUTPUT_TYPE", &["dense"])];
    fn read(env: &Env) -> Result<Self> {
        let connection = Connection::read(env)?;
        let mut idle = Vec::new();
        if connection.is_none() {
            idle.extend(
                CONNECTION
                    .iter()
                    .filter(|item| env.differs(item.0, item.1))
                    .map(|item| item.0),
            );
            for name in ["MEMORY_EMBEDDING_BASE_URL", KEY] {
                if env.text(name)?.is_some() {
                    idle.push(name);
                }
            }
        }
        Ok(Self {
            enabled: env.boolean("MEMORY_EMBEDDING_ENABLED")?,
            connection,
            idle,
            // The profile's own bounds, so the refusal can name the variable.
            max_characters: env
                .integer("MEMORY_EMBEDDING_MAX_TEXT_CHARACTERS", 16..=8192)?
                .map(usize::try_from)
                .transpose()?,
            claim_limit: env
                .integer("MEMORY_EMBEDDING_WORKER_CLAIM_LIMIT", 1..=i64::MAX)?
                .map(usize::try_from)
                .transpose()?,
            request_timeout: duration(
                env,
                "MEMORY_EMBEDDING_REQUEST_TIMEOUT_SECONDS",
                Duration::from_secs(20),
            )?,
            worker: env
                .boolean("MEMORY_EMBEDDING_WORKER_ENABLED")?
                .unwrap_or(true),
            worker_interval: duration(
                env,
                "MEMORY_EMBEDDING_WORKER_INTERVAL_SECONDS",
                Duration::from_secs(5),
            )?,
            retry_seconds: seconds(env, "MEMORY_EMBEDDING_RETRY_INITIAL_SECONDS")?
                .map_or(30, |seconds| seconds.ceil() as i64),
            http_concurrency: env
                .integer("MEMORY_EMBEDDING_HTTP_CONCURRENCY", 1..=1024)?
                .map(usize::try_from)
                .transpose()?
                .or(Some(2)),
            cache_seconds: seconds(env, "MEMORY_EMBEDDING_QUERY_CACHE_TTL_SECONDS")?
                .map_or(600, |seconds| seconds.ceil() as i64),
            cache_entries: env
                .integer("MEMORY_EMBEDDING_QUERY_CACHE_MAX_ENTRIES", 1..=i64::MAX)?
                .unwrap_or(512),
        })
    }
    fn apply(&self, config: &mut Config, _data: &Path) -> Result<()> {
        if self.enabled == Some(false) {
            config.memory.mode = Mode::LexicalOnly;
            config.memory.embedding = None;
            return Ok(());
        }
        if let Some(connection) = &self.connection {
            config.memory.mode = Mode::Hybrid;
            let fresh = config.memory.embedding.is_none();
            let profile = config
                .memory
                .embedding
                .get_or_insert_with(Profile::upstream);
            connection.apply(profile);
            if fresh {
                // Upstream's claim, of which one request carries what its provider takes.
                profile.batch_size = CLAIM.min(profile.provider.batch_limit());
            }
        }
        if let Some(profile) = &mut config.memory.embedding {
            if let Some(characters) = self.max_characters {
                profile.max_characters = characters;
            }
            if let Some(limit) = self.claim_limit {
                // One request carries one claim, and never more than its provider takes.
                profile.batch_size = limit.min(profile.provider.batch_limit());
            }
        }
        Ok(())
    }
    fn notices(&self, _config: &Config, _data: &Path) -> Vec<String> {
        self.idle
            .iter()
            .map(|name| {
                format!(
                    "{name} has no effect until both MEMORY_EMBEDDING_BASE_URL and {KEY} are set"
                )
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::super::given;
    use super::*;

    fn applied(variables: &[(&str, &str)], file: &str) -> Config {
        let mut config: Config = toml::from_str(file).unwrap();
        let settings = given(variables).unwrap();
        settings.apply(&mut config, Path::new("/unused")).unwrap();
        config
    }

    const LEXICAL: &str = "format_version=1\nlisten='127.0.0.1:0'\n[memory]\nmode='lexical-only'\n";

    #[test]
    fn a_connection_needs_an_address_and_a_key_and_starts_from_upstreams_defaults() {
        let half = [
            ("MEMORY_EMBEDDING_BASE_URL", "http://127.0.0.1:9/v1"),
            ("MEMORY_EMBEDDING_API_KEY", " "),
        ];
        assert!(applied(&half, LEXICAL).memory.embedding.is_none());
        let settings = given(&half).unwrap();
        assert_eq!(settings.embedding.idle, ["MEMORY_EMBEDDING_BASE_URL"]);
        let whole = [half[0], ("MEMORY_EMBEDDING_API_KEY", "private-9")];
        let config = applied(&whole, LEXICAL);
        assert!(config.memory.mode == Mode::Hybrid && config.memory.validate().is_ok());
        let profile = config.memory.embedding.unwrap();
        assert_eq!(profile.model, "qwen3.7-text-embedding");
        assert_eq!((profile.dimensions, profile.template_version), (1024, 2));
        assert!(!serde_json::to_string(&profile).unwrap().contains("private"));
        for off in ["MEMORY_EMBEDDING_ENABLED", "MEMORY_SEMANTIC_ENABLED"] {
            let config = applied(&[whole[0], whole[1], (off, "false")], LEXICAL);
            assert!(config.memory.embedding.is_none() && config.memory.validate().is_ok());
        }
    }

    #[test]
    fn a_claim_never_exceeds_what_its_provider_takes() {
        for (provider, limit, batch) in [
            ("qwen_dashscope", "100", 20),
            ("openai_compatible", "1000", 100),
            ("openai_compatible", "3", 3),
        ] {
            let config = applied(
                &[
                    ("MEMORY_EMBEDDING_BASE_URL", "http://127.0.0.1:9/v1"),
                    ("MEMORY_EMBEDDING_API_KEY", "key"),
                    ("MEMORY_EMBEDDING_PROVIDER", provider),
                    ("MEMORY_EMBEDDING_WORKER_CLAIM_LIMIT", limit),
                    ("MEMORY_EMBEDDING_MAX_TEXT_CHARACTERS", "4000"),
                ],
                LEXICAL,
            );
            assert!(config.memory.validate().is_ok());
            let profile = config.memory.embedding.unwrap();
            assert_eq!((profile.batch_size, profile.max_characters), (batch, 4000));
        }
    }

    #[test]
    fn times_and_counts_replace_the_hosts_own() {
        let unset = given(&[]).unwrap().embedding;
        assert_eq!(unset.request_timeout, Duration::from_secs(20));
        assert_eq!(unset.worker_interval, Duration::from_secs(5));
        assert_eq!((unset.retry_seconds, unset.http_concurrency), (30, Some(2)));
        assert_eq!((unset.cache_seconds, unset.cache_entries), (600, 512));
        let set = given(&[
            ("MEMORY_EMBEDDING_REQUEST_TIMEOUT_SECONDS", "1.5"),
            ("MEMORY_EMBEDDING_WORKER_INTERVAL_SECONDS", "0.0000001"),
            ("MEMORY_EMBEDDING_RETRY_INITIAL_SECONDS", "0.2"),
            ("MEMORY_EMBEDDING_HTTP_CONCURRENCY", "3"),
            ("MEMORY_EMBEDDING_QUERY_CACHE_TTL_SECONDS", "300"),
            ("MEMORY_EMBEDDING_QUERY_CACHE_MAX_ENTRIES", "256"),
        ])
        .unwrap()
        .embedding;
        assert_eq!(set.request_timeout, Duration::from_millis(1500));
        assert_eq!(set.worker_interval, Duration::from_millis(1));
        assert_eq!((set.retry_seconds, set.http_concurrency), (1, Some(3)));
        assert_eq!((set.cache_seconds, set.cache_entries), (300, 256));
    }
}
