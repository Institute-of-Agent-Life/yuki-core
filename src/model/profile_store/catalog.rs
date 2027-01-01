use crate::Result;
use serde_json::{Map, Value, json};
use std::{collections::BTreeMap, sync::LazyLock};
use toml_edit::{DocumentMut, Item};

pub(super) const TASKS: [&str; 6] = [
    "chat_agent",
    "memory_extraction",
    "memory_self_reflection",
    "memory_dream",
    "plugin_agent_session",
    "utility_structured",
];

/// The tasks that ask for a structured answer in the way their profile says (oracle _MEMORY_TASKS).
pub(crate) const MEMORY: [&str; 2] = ["memory_dream", "memory_self_reflection"];

static OPENAPI: LazyLock<Value> = LazyLock::new(|| {
    let mut api: Value = serde_json::from_str(include_str!(
        "../../../protocol/baseline-v4/admin-openapi.json"
    ))
    .expect("fixed v4 Admin schema");
    // The fixture is older than the chains; 4.2.1's document has them (oracle admin_api/model_models.py).
    api["components"]["schemas"]["ModelDocument"]["properties"]["fallbacks"] = json!({
        "type":"object","additionalProperties":{"type":"array","items":{"type":"string"}}});
    // So is what bounds a profile's connect phase alone.
    api["components"]["schemas"]["ModelProfileDocument"]["properties"]["connect_timeout_seconds"] =
        json!({"title":"Connect Timeout Seconds","type":"number"});
    // And at what resolution a tool's picture is read (oracle llm/vendor_policy.py ChatWireOptions).
    api["components"]["schemas"]["ChatWireOptions"]["properties"]
        .as_object_mut()
        .expect("fixed v4 Admin schema")
        .extend(tool_image_options());
    // And the memory routes that their profile cannot answer (oracle model_models.py missing_capabilities).
    let bundle = &mut api["components"]["schemas"]["ValidModelBundle"];
    bundle["properties"]["missing_capabilities"] = json!({"title":"Missing Capabilities","type":"object",
        "additionalProperties":{"type":"array","items":{"$ref":"#/components/schemas/ModelCapability"}}});
    bundle["required"]
        .as_array_mut()
        .expect("fixed v4 Admin schema")
        .push(json!("missing_capabilities"));
    // Keep the v4 fixture intact. Yuki 704dd0b domain/audio.py defines the
    // persisted ASR protocol names independently of chat and runtime support.
    let fields = &mut api["components"]["schemas"]["ASRConnection"]["properties"];
    fields["protocol"]["enum"] = json!([
        "chat_completions",
        "audio_transcriptions",
        "deepseek",
        "minimax",
        "xai",
        "gemini"
    ]);
    fields["base_url_env"] = json!({"type":["string", "null"], "default":null});
    api["components"]["schemas"]["EmbeddingConnection"]["properties"]["document_template_version"] = json!({"default":embedding_template(), "minimum":1, "maximum":2,
            "title":"Document Template Version", "type":"integer"});
    api
});

pub(super) fn embedding_template() -> u8 {
    crate::memory::embedding::profile::Profile::upstream().template_version
}

fn tool_image_options() -> Map<String, Value> {
    let one_of = |title: &str, choices: &[&str]| json!({"anyOf":[{"type":"string","enum":choices},{"type":"null"}],"default":null,"title":title});
    [
        (
            "tool_image_detail",
            one_of("Tool Image Detail", &["low", "high", "auto", "original"]),
        ),
        (
            "tool_image_media_resolution",
            one_of(
                "Tool Image Media Resolution",
                &["low", "medium", "high", "ultra_high"],
            ),
        ),
    ]
    .into_iter()
    .map(|(name, schema)| (name.to_owned(), schema))
    .collect()
}

pub(super) fn metadata() -> Result<Value> {
    let mut metadata: Value =
        serde_json::from_str(include_str!("../../../protocol/admin/model-metadata.json"))?;
    metadata["profile_schema"]["properties"]["connect_timeout_seconds"] = json!({"default":10.0,
        "exclusiveMinimum":0,"title":"Connect Timeout Seconds","type":"number"});
    metadata["profile_schema"]["$defs"]["ChatWireOptions"]["properties"]
        .as_object_mut()
        .ok_or("invalid model metadata")?
        .extend(tool_image_options());
    metadata["connection_schemas"]["asr"] = schema("ASRConnection").clone();
    metadata["connection_schemas"]["embedding"]["properties"]["document_template_version"] =
        schema("EmbeddingConnection")["properties"]["document_template_version"].clone();
    Ok(metadata)
}

pub(super) fn schema(name: &str) -> &Value {
    &OPENAPI["components"]["schemas"][name]
}

pub(super) fn validate(name: &str, value: &Value) -> Result<()> {
    let spec = json!({"components":OPENAPI["components"],
        "$ref":format!("#/components/schemas/{name}")});
    if !jsonschema::validator_for(&spec)?.is_valid(value) {
        return Err(if name.ends_with("Body") {
            "invalid_command_body"
        } else {
            "validation_error"
        }
        .into());
    }
    Ok(())
}

pub(super) struct Catalog {
    pub original: DocumentMut,
    pub public: Value,
    pub raw: Value,
    /// Each task's ordered fallback profiles, empty unless configured (oracle #713).
    pub fallbacks: BTreeMap<String, Vec<String>>,
}

fn shape(mut schema: &Value) -> &Value {
    loop {
        if let Some(reference) = schema["$ref"].as_str() {
            schema = &OPENAPI["components"]["schemas"][reference.rsplit('/').next().unwrap_or("")];
        } else if let Some(variants) = schema["anyOf"].as_array() {
            schema = variants
                .iter()
                .find(|item| item["type"] != "null")
                .unwrap_or(schema);
            if schema.get("anyOf").is_some() {
                return schema;
            }
        } else {
            return schema;
        }
    }
}

pub(super) fn public_fields(raw: &Value, definition: &Value) -> Value {
    let definition = shape(definition);
    if let Some(object) = raw.as_object() {
        let mut result = Map::new();
        for (key, value) in object {
            if key == "headers" {
                continue;
            }
            let field = definition["properties"].get(key).or_else(|| {
                definition["additionalProperties"]
                    .as_object()
                    .map(|_| &definition["additionalProperties"])
            });
            if let Some(field) = field {
                result.insert(key.clone(), public_fields(value, field));
            }
        }
        Value::Object(result)
    } else if let Some(array) = raw.as_array() {
        Value::Array(
            array
                .iter()
                .map(|value| public_fields(value, &definition["items"]))
                .collect(),
        )
    } else {
        raw.clone()
    }
}

impl Catalog {
    pub(super) fn parse(text: &str) -> Result<Self> {
        if text.len() > 256 * 1024 {
            return Err("validation_error".into());
        }
        let original: DocumentMut = text.parse().map_err(|_| "validation_error")?;
        let raw: Value = toml::from_str(text).map_err(|_| "validation_error")?;
        let mut public = public_fields(&raw, schema("ModelDocument"));
        if let Some(routes) = public["routes"].as_object_mut() {
            routes.remove("conversation_compaction");
        }
        public["profiles"] = Value::Object(
            raw["profiles"]
                .as_object()
                .ok_or("validation_error")?
                .iter()
                .map(|(name, profile)| {
                    (
                        name.clone(),
                        public_fields(profile, schema("ModelProfileDocument")),
                    )
                })
                .collect(),
        );
        if public["fallbacks"].is_null() {
            public["fallbacks"] = json!({});
        }
        validate_document(&public)?;
        let fallbacks = fallbacks(&public)?;
        Ok(Self {
            original,
            public,
            raw,
            fallbacks,
        })
    }

    pub(super) fn patch(mut self, submitted: &Value) -> Result<String> {
        validate_document(submitted)?;
        let mut effective = submitted.clone();
        if effective["routes"].get("conversation_compaction").is_none()
            && let Some(original) = self.raw["routes"].get("conversation_compaction")
        {
            effective["routes"]["conversation_compaction"] = original.clone();
        }
        // An older client does not know the field; only a value it gives, an empty one too, changes
        // what is saved (oracle admin/config_files.py).
        if effective["fallbacks"].is_null() {
            effective["fallbacks"] = self.raw["fallbacks"].clone();
        }
        if effective["fallbacks"]
            .as_object()
            .is_some_and(Map::is_empty)
        {
            effective["fallbacks"] = Value::Null;
        }
        let mut root = Item::Table(self.original.as_table().clone());
        patch_schema(&mut root, &effective, schema("ModelDocument"))?;
        *self.original.as_table_mut() = root.into_table().map_err(|_| "validation_error")?;
        let text = self.original.to_string();
        Self::parse(&text)?;
        Ok(text)
    }

    /// A digest of everything written at a place, the fields that are never shown among them.
    fn whole(&self, path: &[&str]) -> String {
        let mut place = &self.raw;
        for name in path {
            place = &place[*name];
        }
        crate::memory::scope::hash(place)
    }

    /// The digest of each profile the edits add, as the file holds it now.
    pub(super) fn added(&self, edits: &Value) -> Vec<(usize, String)> {
        let edits = edits.as_array().into_iter().flatten().enumerate();
        edits
            .filter(|(_, edit)| edit["before"].is_null() && !edit["after"].is_null())
            .filter_map(|(index, edit)| match edit["path"].as_array()?.as_slice() {
                [group, name] if group == "profiles" => {
                    Some((index, self.whole(&["profiles", name.as_str()?])))
                }
                _ => None,
            })
            .collect()
    }

    /// Set or remove named places, each only while it still has the value it is said to replace. `whole` tells the
    /// digest of a profile as it was, what is never shown among it: one that goes must still be it, and one that
    /// comes back must be it again.
    /// A place outside the public document is reached the same way; everything else stays as written.
    pub(super) fn edit(mut self, edits: &[Value]) -> Result<String> {
        for edit in edits {
            let path = edit["path"]
                .as_array()
                .into_iter()
                .flatten()
                .map(|name| name.as_str().ok_or("validation_error"))
                .collect::<std::result::Result<Vec<_>, _>>()?;
            // Header material is never named here; a copied profile takes it along.
            if path.is_empty() || path.get(2) == Some(&"headers") {
                return Err("validation_error".into());
            }
            let mut before = &self.raw;
            for name in &path {
                before = &before[*name];
            }
            let mut before = before.clone();
            if let (["profiles", _], Some(fields)) = (path.as_slice(), before.as_object_mut()) {
                fields.remove("headers");
            }
            if before != edit["before"]
                || edit["whole"].is_string()
                    && edit["after"].is_null()
                    && edit["whole"] != json!(self.whole(&path))
            {
                return Err("version_conflict".into());
            }
            place(self.original.as_table_mut(), &path, &edit["after"])?;
            if let (Some(from), ["profiles", to], false) = (
                edit["headers_of"].as_str(),
                path.as_slice(),
                edit["after"].is_null(),
            ) {
                let source = self.original["profiles"].get(from);
                let headers = source.and_then(|profile| profile.get("headers")).cloned();
                if let Some(headers) = headers {
                    self.original["profiles"][*to]["headers"] = headers;
                }
            }
        }
        let text = self.original.to_string();
        let written = Self::parse(&text)?;
        for edit in edits.iter().filter(|edit| !edit["after"].is_null()) {
            let path = &edit["path"];
            let name = path[1]
                .as_str()
                .filter(|_| path[0] == "profiles" && path[2].is_null());
            if let (Some(whole), Some(name)) = (edit["whole"].as_str(), name)
                && written.whole(&["profiles", name]) != whole
            {
                return Err(crate::refused("它原有的请求头已经找不回来，没有修改。"));
            }
        }
        Ok(text)
    }
}

fn place(table: &mut dyn toml_edit::TableLike, path: &[&str], value: &Value) -> Result<()> {
    let (name, rest) = path.split_first().ok_or("validation_error")?;
    if rest.is_empty() {
        if value.is_null() {
            table.remove(name);
        } else if let Some(original) = table.get_mut(name).filter(|_| !value.is_object()) {
            replace(original, value)?;
        } else {
            table.insert(name, item(value)?);
        }
        return Ok(());
    }
    if table.get(name).is_none() {
        if value.is_null() {
            return Ok(());
        }
        table.insert(name, Item::Table(toml_edit::Table::new()));
    }
    let inner = table.get_mut(name).and_then(Item::as_table_like_mut);
    place(inner.ok_or("validation_error")?, rest, value)
}

fn item(value: &Value) -> Result<Item> {
    let Some(fields) = value.as_object() else {
        let mut item = Item::None;
        replace(&mut item, value)?;
        return Ok(item);
    };
    let mut table = toml_edit::Table::new();
    for (name, value) in fields.iter().filter(|(_, value)| !value.is_null()) {
        table.insert(name, item(value)?);
    }
    Ok(Item::Table(table))
}

fn patch_schema(target: &mut Item, submitted: &Value, definition: &Value) -> Result<()> {
    let definition = shape(definition);
    let Some(object) = submitted.as_object() else {
        return replace(target, submitted);
    };
    if target.is_none() {
        *target = Item::Table(toml_edit::Table::new());
    }
    let table = target.as_table_like_mut().ok_or("validation_error")?;
    if let Some(properties) = definition["properties"].as_object() {
        for (key, field) in properties {
            // Header material remains exclusively in its existing server-side section.
            if key == "headers" {
                continue;
            }
            let value = &submitted[key];
            if value.is_null() {
                table.remove(key);
                continue;
            }
            patch_entry(table, key, value, field)?;
        }
    } else if definition["additionalProperties"].is_object() {
        let removed: Vec<String> = table
            .iter()
            .filter(|(key, _)| !object.contains_key(*key))
            .map(|(key, _)| key.to_owned())
            .collect();
        for key in removed {
            table.remove(&key);
        }
        for (key, value) in object {
            patch_entry(table, key, value, &definition["additionalProperties"])?;
        }
    } else {
        return Err("validation_error".into());
    }
    Ok(())
}

fn patch_entry(
    table: &mut dyn toml_edit::TableLike,
    key: &str,
    value: &Value,
    definition: &Value,
) -> Result<()> {
    if let Some(original) = table.get_mut(key) {
        patch_schema(original, value, definition)
    } else {
        let mut item = Item::None;
        patch_schema(&mut item, value, definition)?;
        table.insert(key, item);
        Ok(())
    }
}

fn replace(original: &mut Item, value: &Value) -> Result<()> {
    let mut prior_document = DocumentMut::new();
    prior_document["value"] = original.clone();
    let previous: Value = toml::from_str(&prior_document.to_string()).unwrap_or(Value::Null);
    if previous.get("value") == Some(value) {
        return Ok(());
    }
    let encoded = toml::to_string(&json!({"value":value})).map_err(|_| "validation_error")?;
    let mut document: DocumentMut = encoded.parse().map_err(|_| "validation_error")?;
    let mut replacement = document.remove("value").ok_or("validation_error")?;
    if let (Some(before), Some(after)) = (original.as_value(), replacement.as_value_mut()) {
        *after.decor_mut() = before.decor().clone();
    }
    *original = replacement;
    Ok(())
}

fn validate_document(document: &Value) -> Result<()> {
    validate("ModelDocument", document)?;
    if document["schema_version"] != 3 {
        return Err("validation_error".into());
    }
    let asr = &document["asr"];
    if asr.is_object()
        && asr["enabled"] != false
        && (asr["model"].as_str().is_none_or(str::is_empty)
            || (asr["base_url"].as_str().is_none_or(str::is_empty)
                && asr["base_url_env"].as_str().is_none_or(str::is_empty)))
    {
        return Err("validation_error".into());
    }
    for name in ["embedding", "vision", "asr"] {
        if let Some(base) = document[name]["base_url"]
            .as_str()
            .filter(|v| !v.is_empty())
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
    }
    let profiles = document["profiles"].as_object().ok_or("validation_error")?;
    for target in std::iter::once(&document["search_connection"])
        .chain(profiles.values().map(|p| &p["search_connection"]))
    {
        if target.as_str().is_some_and(|id| !profiles.contains_key(id)) {
            return Err("validation_error".into());
        }
    }
    for (name, profile) in profiles {
        if name.is_empty()
            || !name
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c))
        {
            return Err("validation_error".into());
        }
        for field in ["base_url_env", "model_env", "reasoning_effort_env"] {
            if let Some(alias) = profile[field].as_str()
                && alias.is_empty()
            {
                return Err("validation_error".into());
            }
        }
        if (profile.get("model_env").is_none()
            && profile["model"].as_str().is_none_or(str::is_empty))
            || (profile["provider"]
                .as_str()
                .is_some_and(|p| !p.eq_ignore_ascii_case("fake"))
                && profile.get("base_url_env").is_none()
                && profile["base_url"].as_str().is_none_or(str::is_empty))
            || profile["thinking_mode"]
                .as_str()
                .is_some_and(|mode| !matches!(mode, "enabled" | "disabled" | "configurable"))
        {
            return Err("validation_error".into());
        }
        if let Some(endpoint) = profile["base_url"]
            .as_str()
            .filter(|value| !value.is_empty())
        {
            let endpoint = reqwest::Url::parse(endpoint).map_err(|_| "validation_error")?;
            if !matches!(endpoint.scheme(), "http" | "https")
                || !endpoint.username().is_empty()
                || endpoint.password().is_some()
                || endpoint.query().is_some()
                || endpoint.fragment().is_some()
            {
                return Err("validation_error".into());
            }
        }
        for field in ["timeout_seconds", "default_max_output_tokens"] {
            if profile[field]
                .as_f64()
                .is_none_or(|n| !n.is_finite() || n <= 0.0)
            {
                return Err("validation_error".into());
            }
        }
        if profile["provider"].as_str().is_none_or(str::is_empty)
            || profile["max_retries"].as_u64().is_none()
            || profile["default_temperature"]
                .as_f64()
                .is_none_or(|n| !(0.0..=2.0).contains(&n))
        {
            return Err("validation_error".into());
        }
    }
    let routes = document["routes"].as_object().ok_or("validation_error")?;
    if TASKS.iter().any(|task| {
        routes
            .get(*task)
            .and_then(Value::as_str)
            .is_none_or(|name| !profiles.contains_key(name))
    }) || routes
        .keys()
        .any(|task| {
            !matches!(
                task.as_str(),
                "conversation_compaction" | super::images::TASK
            ) && !TASKS.contains(&task.as_str())
        })
        // Drawing is optional; a route that names it names an existing profile.
        || routes
            .get(super::images::TASK)
            .is_some_and(|id| id.as_str().is_none_or(|id| !profiles.contains_key(id)))
    {
        return Err("validation_error".into());
    }
    for task in ["chat_agent", "plugin_agent_session"] {
        let name = routes[task].as_str().ok_or("validation_error")?;
        if !profiles[name]["capabilities"]
            .as_array()
            .is_some_and(|caps| caps.contains(&json!("tools")))
        {
            return Err("validation_error".into());
        }
    }
    Ok(())
}

/// What a profile has to declare to give a structured answer the way it says it does.
pub(crate) fn needed(profile: &Value) -> Option<&'static str> {
    match profile["structured_output_mode"]
        .as_str()
        .unwrap_or("function_tool")
    {
        "function_tool" => Some("tools"),
        "json_schema" => Some("structured_output"),
        _ => None,
    }
}

/// The memory tasks whose profile cannot give the structured answer they ask for, and what it lacks
/// (oracle ModelProfileCatalog.missing_capabilities).
pub(crate) fn lacking(public: &Value) -> BTreeMap<&'static str, Vec<&'static str>> {
    MEMORY
        .into_iter()
        .filter_map(|task| {
            let profile = &public["profiles"][public["routes"][task].as_str()?];
            let capability = needed(profile)?;
            let declared = profile["capabilities"]
                .as_array()
                .is_some_and(|all| all.iter().any(|name| name == capability));
            (!declared).then(|| (task, vec![capability]))
        })
        .collect()
}

/// Whether a change brings a memory route that cannot work. One that was there before stays, so that
/// other settings can be changed beside it (oracle validate_changes).
pub(super) fn newly_lacking(before: Option<&Value>, after: &Value) -> bool {
    let old = before.map(lacking).unwrap_or_default();
    lacking(after).into_iter().any(|(task, missing)| {
        old.get(task) != Some(&missing)
            || before.is_some_and(|before| before["routes"][task] != after["routes"][task])
    })
}

/// The chains of the document's `[fallbacks]` table, each one that could work.
fn fallbacks(public: &Value) -> Result<BTreeMap<String, Vec<String>>> {
    let mut chains = BTreeMap::new();
    let Some(table) = public.get("fallbacks") else {
        return Ok(chains);
    };
    let profiles = public["profiles"].as_object().ok_or("validation_error")?;
    for (task, chain) in table.as_object().ok_or("validation_error")? {
        // The retired compaction route stays readable, and so does its chain.
        if task == "conversation_compaction" {
            continue;
        }
        if task != super::images::TASK && !TASKS.contains(&task.as_str()) {
            return Err("validation_error".into());
        }
        let head = public["routes"][task].as_str().ok_or("validation_error")?;
        let mut ids: Vec<String> = Vec::new();
        for id in chain.as_array().ok_or("validation_error")? {
            let id = id.as_str().ok_or("validation_error")?;
            let profile = profiles.get(id).ok_or("validation_error")?;
            if id == head || ids.iter().any(|seen| seen == id) {
                return Err("validation_error".into());
            }
            // A tool-calling task cannot fall back to a profile that cannot call its tools.
            if matches!(task.as_str(), "chat_agent" | "plugin_agent_session")
                && !profile["capabilities"]
                    .as_array()
                    .is_some_and(|caps| caps.contains(&json!("tools")))
            {
                return Err("validation_error".into());
            }
            ids.push(id.to_owned());
        }
        if !ids.is_empty() {
            chains.insert(task.clone(), ids);
        }
    }
    Ok(chains)
}

#[cfg(test)]
pub(super) const ORIGINAL: &str = r#"schema_version = 3
# deployment annotation remains owned by the operator
deployment_note = 'keep this exact quoting'

[profiles.primary]
provider = 'fixture'
protocol = 'chat_completions'
base_url = 'http://127.0.0.1:12001/v1'
api_key_env = 'MODEL_TEST_KEY'
model = 'before' # model annotation
timeout_seconds = 30.0
max_retries = 0
default_temperature = 0.1
default_max_output_tokens = 128
capabilities = ['tools']
operator_extension = 'retain this unknown field'
[profiles.primary.headers]
x-private-provider = 'header-canary'

[routes]
# routes annotation
chat_agent = 'primary'
memory_extraction = 'primary'
memory_self_reflection = 'primary'
memory_dream = 'primary'
plugin_agent_session = 'primary'
utility_structured = 'primary'
"#;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_added_profile_is_taken_back_only_while_nothing_of_it_changed() {
        let original = Catalog::parse(ORIGINAL).unwrap();
        let copy = original.public["profiles"]["primary"].clone();
        let edits =
            json!([{"path":["profiles","copy"],"before":null,"after":copy,"headers_of":"primary"}]);
        let saved = original.edit(edits.as_array().unwrap()).unwrap();
        let written = Catalog::parse(&saved).unwrap();
        let added = written.added(&edits);
        assert_eq!(added.len(), 1);
        assert!(!added[0].1.contains("header-canary"));
        let mut now = written.raw["profiles"]["copy"].clone();
        now.as_object_mut().unwrap().remove("headers");
        let back =
            [json!({"path":["profiles","copy"],"before":now,"after":null,"whole":added[0].1})];
        // Only its headers differ since.
        let mut changed = saved.parse::<DocumentMut>().unwrap();
        changed["profiles"]["copy"]["headers"]["x-private-provider"] = toml_edit::value("later");
        let changed = changed.to_string();
        for (text, kept) in [(&saved, true), (&changed, false)] {
            assert_eq!(Catalog::parse(text).unwrap().edit(&back).is_ok(), kept);
        }
        // Taken back and put there again it is the same, its headers too, or it is not put there.
        let without = Catalog::parse(&saved).unwrap().edit(&back).unwrap();
        let again = [
            json!({"path":["profiles","copy"],"before":null,"after":back[0]["before"],
            "whole":added[0].1,"headers_of":"primary"}),
        ];
        let restored = Catalog::parse(&without).unwrap().edit(&again).unwrap();
        let restored = Catalog::parse(&restored).unwrap();
        assert_eq!(restored.raw["profiles"], written.raw["profiles"]);
        let other = without.replace("header-canary", "another");
        assert!(Catalog::parse(&other).unwrap().edit(&again).is_err());
    }

    #[test]
    fn profile_patch_keeps_unknown_fields_comments_and_hidden_headers() {
        let original = Catalog::parse(ORIGINAL).unwrap();
        let mut public = original.public.clone();
        assert!(public.get("deployment_note").is_none());
        assert!(public["profiles"]["primary"].get("headers").is_none());
        assert!(!public.to_string().contains("header-canary"));
        assert!(
            public["profiles"]["primary"]
                .get("operator_extension")
                .is_none()
        );
        public["profiles"]["primary"]["model"] = json!("after");
        let saved = original.patch(&public).unwrap();
        for fragment in [
            "# deployment annotation remains owned by the operator",
            "deployment_note = 'keep this exact quoting'",
            "# model annotation",
            "operator_extension = 'retain this unknown field'",
            "x-private-provider = 'header-canary'",
            "# routes annotation",
            "capabilities = ['tools']",
        ] {
            assert!(saved.contains(fragment), "lost {fragment}");
        }
        assert_eq!(Catalog::parse(&saved).unwrap().public, public);
    }

    #[test]
    fn fallbacks_are_part_of_the_admin_document_and_survive_a_save_without_them() {
        let chained = ORIGINAL.replace(
            "[routes]",
            "[profiles.backup]\nprovider = 'fixture'\nbase_url = 'http://127.0.0.1:12002/v1'\nmodel = 'backup'\ntimeout_seconds = 30.0\nmax_retries = 0\ndefault_temperature = 0.1\ndefault_max_output_tokens = 128\ncapabilities = ['tools']\n\n[fallbacks]\nchat_agent = ['backup'] # chain annotation\n\n[routes]",
        );
        let original = Catalog::parse(&chained).unwrap();
        assert_eq!(
            original.public["fallbacks"],
            json!({"chat_agent":["backup"]})
        );
        assert_eq!(original.fallbacks["chat_agent"], ["backup"]);
        let mut public = original.public.clone();
        public["profiles"]["primary"]["model"] = json!("after");
        // What an older client sends, which knows no chains.
        let mut older = public.clone();
        older.as_object_mut().unwrap().remove("fallbacks");
        for sent in [&public, &older] {
            let saved = Catalog::parse(&chained).unwrap().patch(sent).unwrap();
            assert!(saved.contains("chat_agent = ['backup'] # chain annotation"));
        }
        let mut cleared = public.clone();
        cleared["fallbacks"] = json!({});
        let saved = original.patch(&cleared).unwrap();
        assert!(Catalog::parse(&saved).unwrap().fallbacks.is_empty());
        // Removing a profile a chain names is refused, not silently dropped from the chain.
        let original = Catalog::parse(&chained).unwrap();
        let mut public = original.public.clone();
        public["profiles"].as_object_mut().unwrap().remove("backup");
        assert!(original.patch(&public).is_err());
        assert!(Catalog::parse(ORIGINAL).unwrap().fallbacks.is_empty());
    }

    #[test]
    fn fallbacks_reject_unknown_tasks_missing_repeated_head_and_toolless_profiles() {
        let backup = "[profiles.backup]\nprovider = 'fixture'\nbase_url = 'http://127.0.0.1:12002/v1'\nmodel = 'backup'\ntimeout_seconds = 30.0\nmax_retries = 0\ndefault_temperature = 0.1\ndefault_max_output_tokens = 128\n";
        for (tools, chain, ok) in [
            (
                "capabilities = ['tools']",
                "memory_dream = ['backup']",
                true,
            ),
            (
                "capabilities = ['tools']",
                "conversation_compaction = ['gone']",
                true,
            ),
            (
                "capabilities = ['tools']",
                "unknown_task = ['backup']",
                false,
            ),
            (
                "capabilities = ['tools']",
                "memory_dream = ['missing']",
                false,
            ),
            (
                "capabilities = ['tools']",
                "memory_dream = ['primary']",
                false,
            ),
            (
                "capabilities = ['tools']",
                "memory_dream = ['backup','backup']",
                false,
            ),
            ("capabilities = []", "chat_agent = ['backup']", false),
            ("capabilities = []", "memory_dream = ['backup']", true),
        ] {
            let text = ORIGINAL.replace(
                "[routes]",
                &format!("{backup}{tools}\n\n[fallbacks]\n{chain}\n\n[routes]"),
            );
            assert_eq!(Catalog::parse(&text).is_ok(), ok, "{chain} with {tools}");
        }
    }

    #[test]
    fn a_memory_route_that_cannot_answer_is_kept_but_never_new() {
        let good = json!({"routes":{"memory_dream":"a","memory_self_reflection":"a"},"profiles":{
            "a":{"capabilities":["tools"]},"b":{"capabilities":[]},
            "c":{"capabilities":["tools"],"structured_output_mode":"json_schema"},
            "d":{"capabilities":[],"structured_output_mode":"text_json"}}});
        let routed = |name: &str| {
            let mut changed = good.clone();
            changed["routes"]["memory_dream"] = json!(name);
            changed
        };
        assert!(lacking(&good).is_empty() && lacking(&routed("d")).is_empty());
        assert_eq!(
            lacking(&routed("c")),
            BTreeMap::from([("memory_dream", vec!["structured_output"])])
        );
        let old = routed("b");
        assert!(newly_lacking(Some(&good), &old) && newly_lacking(None, &old));
        let mut beside = old.clone();
        beside["profiles"]["a"]["timeout_seconds"] = json!(12);
        assert!(!newly_lacking(Some(&old), &beside));
        let mut other = old.clone();
        other["profiles"]["e"] = json!({"capabilities":[]});
        other["routes"]["memory_dream"] = json!("e");
        assert!(newly_lacking(Some(&old), &other));
        assert!(!newly_lacking(Some(&old), &routed("d")));
    }

    #[test]
    fn profile_noop_round_trips_original_toml_bytes() {
        let original = Catalog::parse(ORIGINAL).unwrap();
        let public = original.public.clone();
        assert_eq!(original.patch(&public).unwrap(), ORIGINAL);
    }

    #[test]
    fn retired_compaction_route_remains_readable_without_becoming_an_active_task() {
        let old = ORIGINAL.replace(
            "[routes]",
            "[routes]\nconversation_compaction = 'retired_missing_profile' # original metadata",
        );
        let original = Catalog::parse(&old).unwrap();
        assert!(
            original.public["routes"]
                .get("conversation_compaction")
                .is_none()
        );
        let public = original.public.clone();
        assert_eq!(original.patch(&public).unwrap(), old);
    }

    #[test]
    fn profile_writer_rejects_hidden_headers_bad_routes_and_invalid_bounds() {
        let original = Catalog::parse(ORIGINAL).unwrap().public;
        for (pointer, value) in [
            ("/schema_version", json!(2)),
            ("/profiles/primary/timeout_seconds", json!(0)),
            ("/profiles/primary/max_retries", json!(-1)),
            ("/profiles/primary/default_temperature", json!(3)),
            ("/profiles/primary/model", json!("")),
            (
                "/profiles/primary/base_url",
                json!("https://user:private-key@model.invalid/v1"),
            ),
            ("/profiles/primary/capabilities", json!([])),
            ("/routes/chat_agent", json!("missing")),
        ] {
            let mut changed = original.clone();
            *changed.pointer_mut(pointer).unwrap() = value;
            assert!(
                Catalog::parse(ORIGINAL).unwrap().patch(&changed).is_err(),
                "{pointer}"
            );
        }
        let mut alias = original.clone();
        alias["profiles"]["primary"]["base_url_env"] = json!("");
        assert!(Catalog::parse(ORIGINAL).unwrap().patch(&alias).is_err());
        alias["profiles"]["primary"]["base_url_env"] = json!("custom_endpoint");
        assert!(Catalog::parse(ORIGINAL).unwrap().patch(&alias).is_ok());
        alias["profiles"]["secondary"] = original["profiles"]["primary"].clone();
        let added = Catalog::parse(ORIGINAL).unwrap().patch(&alias).unwrap();
        assert_eq!(Catalog::parse(&added).unwrap().public, alias);
        let mut hidden = original;
        hidden["profiles"]["primary"]["headers"] = json!({"x-private-provider":"forged"});
        assert!(Catalog::parse(ORIGINAL).unwrap().patch(&hidden).is_err());
    }
}
