use crate::Result;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::sync::LazyLock;
use unicode_normalization::UnicodeNormalization;

#[derive(Clone, Copy, Default, clap::ValueEnum, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "kebab-case")]
pub enum Mode {
    #[default]
    Hybrid,
    LexicalOnly,
}
impl Mode {
    pub fn label(self) -> &'static str {
        match self {
            Self::Hybrid => "hybrid",
            Self::LexicalOnly => "lexical-only",
        }
    }
}
#[derive(Default, Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    #[serde(default)]
    pub mode: Mode,
    pub embedding: Option<Profile>,
}
impl Config {
    pub fn validate(&self) -> Result<()> {
        match (&self.mode,&self.embedding) {
            (Mode::Hybrid,Some(p))=>p.validate(),
            (Mode::Hybrid,None)=>Err("hybrid memory requires [memory.embedding]; configure it or explicitly select lexical-only".into()),
            (Mode::LexicalOnly, None)=>Ok(()),
            (Mode::LexicalOnly,Some(_))=>Err("lexical-only memory cannot enable an embedding route".into()),
        }
    }
}
#[derive(Clone, Copy, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Dialect {
    OpenaiCompatible,
    QwenDashscope,
}
impl Dialect {
    /// The most texts one request may carry.
    pub(crate) fn batch_limit(self) -> usize {
        match self {
            Self::OpenaiCompatible => 100,
            Self::QwenDashscope => 20,
        }
    }
}
#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    pub provider: Dialect,
    pub model: String,
    pub base_url: String,
    pub dimensions: usize,
    pub key_env: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub credential_hash: Option<String>,
    #[serde(skip)]
    pub credential: Option<std::sync::Arc<String>>,
    #[serde(default = "batch")]
    pub batch_size: usize,
    #[serde(default = "limit")]
    pub max_characters: usize,
    #[serde(default = "current_template")]
    pub template_version: u8,
    #[serde(default = "instruct")]
    pub query_instruction: String,
}
/// The most characters one document may send.
const LONGEST: usize = 8192;
/// As many as upstream's provider takes at once.
fn batch() -> usize {
    20
}
fn current_template() -> u8 {
    2
}
fn limit() -> usize {
    4000
}
fn instruct() -> String {
    "Retrieve personal memory facts relevant to the conversational query.".into()
}
pub fn digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}
impl Profile {
    /// Upstream's default connection, still without an address or a key.
    pub(crate) fn upstream() -> Self {
        Self {
            provider: Dialect::QwenDashscope,
            model: "qwen3.7-text-embedding".into(),
            base_url: String::new(),
            dimensions: 1024,
            key_env: None,
            credential_hash: None,
            credential: None,
            batch_size: batch(),
            max_characters: limit(),
            template_version: current_template(),
            query_instruction: instruct(),
        }
    }
    fn validate(&self) -> Result<()> {
        let url = reqwest::Url::parse(&self.base_url)?;
        if !matches!(url.scheme(), "http" | "https")
            || url.query().is_some()
            || url.fragment().is_some()
            || !url.username().is_empty()
            || url.password().is_some()
            || self.model.trim().is_empty()
            || !(1..=8192).contains(&self.dimensions)
            || !(1..=self.provider.batch_limit()).contains(&self.batch_size)
            || !(16..=LONGEST).contains(&self.max_characters)
            || !matches!(self.template_version, 1 | 2)
            || (self.provider == Dialect::QwenDashscope
                && (self.key_env.is_none()
                    || self.dimensions != 1024
                    || self.query_instruction.trim().is_empty()))
        {
            return Err("invalid embedding route, model, dimensions or batch limits".into());
        }
        if let Some(key) = &self.key_env
            && (key.is_empty()
                || self
                    .credential
                    .as_ref()
                    .map(|v| v.as_str())
                    .filter(|v| !v.is_empty())
                    .is_none()
                    && std::env::var(key).ok().is_none_or(|value| value.is_empty()))
        {
            return Err("configured embedding credential unavailable".into());
        }
        Ok(())
    }
    pub fn identity(&self) -> String {
        let mut values = json!([
            self.provider,
            self.model,
            self.base_url.trim_end_matches('/'),
            self.dimensions,
            "dense",
            self.template_version,
            self.max_characters,
            self.query_instruction,
            self.key_env
        ]);
        if let Some(hash) = &self.credential_hash {
            values
                .as_array_mut()
                .expect("identity array")
                .push(json!(hash));
        }
        digest(values.to_string().as_bytes())
    }
    pub fn endpoint(&self) -> String {
        format!(
            "{}{}",
            self.base_url.trim_end_matches('/'),
            match self.provider {
                Dialect::OpenaiCompatible => "/embeddings",
                Dialect::QwenDashscope => "/services/embeddings/text-embedding/text-embedding",
            }
        )
    }
    pub fn wire(&self, texts: &[String], query: bool) -> Value {
        match self.provider {
            Dialect::OpenaiCompatible => {
                json!({"model":self.model,"input":texts,"dimensions":self.dimensions,"encoding_format":"float"})
            }
            Dialect::QwenDashscope => {
                let mut parameters = json!({"text_type":if query{"query"}else{"document"},"dimension":self.dimensions,"output_type":"dense"});
                if query {
                    parameters["instruct"] = json!(self.query_instruction);
                }
                json!({"model":self.model,"input":{"texts":texts},"parameters":parameters})
            }
        }
    }
    pub fn rows(&self, raw: &Value, n: usize) -> Vec<Option<Vec<f32>>> {
        let (rows, index) = match self.provider {
            Dialect::OpenaiCompatible => (&raw["data"], "index"),
            Dialect::QwenDashscope => (&raw["output"]["embeddings"], "text_index"),
        };
        let mut out = vec![None; n];
        let mut seen = vec![false; n];
        for row in rows.as_array().into_iter().flatten() {
            let Some(i) = row[index]
                .as_u64()
                .and_then(|i| usize::try_from(i).ok())
                .filter(|i| *i < n)
            else {
                return vec![None; n];
            };
            if seen[i] {
                out[i] = None;
                continue;
            }
            seen[i] = true;
            if let Ok(values) = serde_json::from_value::<Vec<f32>>(row["embedding"].clone())
                && values.len() == self.dimensions
                && values.iter().all(|v| v.is_finite())
                && values.iter().any(|v| *v != 0.0)
            {
                out[i] = Some(values);
            }
        }
        out
    }
}
static DIGITS: LazyLock<regex::Regex> = LazyLock::new(|| regex::Regex::new(r"\d+").unwrap());
pub fn bounded(text: &str, max: usize, version: u8) -> String {
    let clean: String = text
        .nfkc()
        .map(|c| {
            if matches!(c,'\0'..='\u{8}'|'\u{b}'|'\u{c}'|'\u{e}'..='\u{1f}'|'\u{7f}') {
                ' '
            } else {
                c
            }
        })
        .collect();
    let anon = if version == 1 {
        DIGITS.replace_all(&clean, |c: &regex::Captures<'_>| {
            if (5..=20).contains(&c[0].chars().count()) {
                "[id]".to_string()
            } else {
                c[0].to_string()
            }
        })
    } else {
        std::borrow::Cow::Borrowed(clean.as_str())
    };
    anon.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(max)
        .collect()
}
pub fn document(
    kind: &str,
    category: &str,
    key: &str,
    body: &str,
    max: usize,
    version: u8,
) -> String {
    format!(
        "Kind: {}\nCategory: {}\nKey: {}\nFact: {}",
        bounded(kind, max, version),
        bounded(category, max, version),
        bounded(key, max, version),
        bounded(body, max, version)
    )
    .chars()
    .take(max)
    .collect()
}
/// Whether the text `hash` was made from is the same after the fact's kind, category, key and body became
/// `after`. Neither the template nor the limit of the request is kept, but the text it sent is the start of the
/// document under one of the templates, so an equal start with that hash is the text itself.
pub(crate) fn unchanged(before: [&str; 4], after: [&str; 4], hash: &str) -> bool {
    let texts = [1, 2].map(|version| {
        [before, after].map(|[kind, category, key, body]| {
            document(kind, category, key, body, usize::MAX, version)
        })
    });
    if texts.iter().all(|[before, after]| before == after) {
        return true;
    }
    texts.iter().any(|[before, after]| {
        let (length, same) = (before.chars().count(), before == after);
        let mut start = Sha256::new();
        before
            .chars()
            .zip(after.chars())
            .take(LONGEST)
            .take_while(|(old, new)| old == new)
            .enumerate()
            .any(|(n, (c, _))| {
                start.update(c.encode_utf8(&mut [0; 4]).as_bytes());
                (same || n + 1 < length) && format!("{:x}", start.clone().finalize()) == hash
            })
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn a_changed_fact_keeps_the_vector_of_a_text_that_did_not_change() {
        let fact = |key, body| ["fact", "people", key, body];
        let sent = |[kind, category, key, body]: [&str; 4], max, version| {
            digest(document(kind, category, key, body, max, version).as_bytes())
        };
        let (old, new) = (
            fact("friend", "常和 1001 一起玩"),
            fact("friend", "常和 某人 一起玩"),
        );
        assert!(!unchanged(old, new, &sent(old, 2048, 2)));
        assert!(!unchanged(old, new, &sent(old, 2048, 1)));
        // The number stood after the limit, so the request never carried it.
        assert!(unchanged(old, new, &sent(old, 40, 2)));
        assert!(unchanged(old, old, &sent(old, 2048, 2)));
        // The first template already sent a long number as "[id]".
        let (old, new) = (fact("friend", "10010 来过"), fact("friend", "[id] 来过"));
        assert!(unchanged(old, new, &sent(old, 2048, 1)));
        assert!(!unchanged(old, new, &sent(old, 2048, 2)));
        let key = fact("1001", "常和 1001 一起玩");
        assert!(!unchanged(
            key,
            fact("某人", "常和 1001 一起玩"),
            &sent(key, 2048, 2)
        ));
    }
    #[test]
    fn current_template_preserves_numbers_and_separates_the_profile_cache() {
        let text = "Ａ１２３４ \t 12345 12345678901234567890 123456789012345678901";
        assert_eq!(
            bounded(text, 100, 1),
            "A1234 [id] [id] 123456789012345678901"
        );
        assert_eq!(
            bounded(text, 100, 2),
            "A1234 12345 12345678901234567890 123456789012345678901"
        );
        let mut cfg:Profile=serde_json::from_value(json!({"provider":"openai_compatible","base_url":"http://127.0.0.1/v1","model":"fixture","dimensions":2})).unwrap();
        assert_eq!(cfg.template_version, 2);
        let current = cfg.identity();
        cfg.template_version = 1;
        assert_ne!(cfg.identity(), current);
        cfg.template_version = 3;
        assert!(cfg.validate().is_err());
    }
    #[test]
    fn matches_the_original_v4_document_and_four_physical_request_bodies() {
        let v: Value =
            serde_json::from_str(include_str!("../../../fixtures/embedding/v4-wire.json")).unwrap();
        let f = &v["fields"];
        let text = document(
            f["kind"].as_str().unwrap(),
            f["category"].as_str().unwrap(),
            f["memory_key"].as_str().unwrap(),
            f["content"].as_str().unwrap(),
            2048,
            1,
        );
        assert_eq!(text, v["projection"]);
        assert_eq!(digest(text.as_bytes()), v["sha256"]);
        for (i, wire) in v["wires"].as_array().unwrap().iter().enumerate() {
            let p:Profile=serde_json::from_value(json!({"base_url":"http://127.0.0.1/v1","provider":if i<2 {"openai_compatible"}else{"qwen_dashscope"},"model":if i<2 {"fixture"}else{"fixture-q"},"dimensions":if i<2{2}else{1024}})).unwrap();
            assert!(p.endpoint().ends_with(wire["path"].as_str().unwrap()));
            assert_eq!(
                p.wire(
                    &[if i % 2 == 1 {
                        "茶".into()
                    } else {
                        text.clone()
                    }],
                    i % 2 == 1
                ),
                wire["body"]
            );
        }
    }
}
