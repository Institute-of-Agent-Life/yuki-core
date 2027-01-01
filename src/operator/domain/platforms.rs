//! Platform configuration is a versioned pair. Only staged files contain secret values.
//! A retained request can resume after either rename, including across a process restart.
use super::*;
use crate::media::blob::Snapshot;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

const CONFIG: &str = "platforms.toml";
const KEYS: &str = "platforms.secrets.json";
const ACTIVE: &str = "control-platform-active-operation";
const NAMES: [&str; 4] = ["telegram", "feishu", "lark", "qq_official"];
const LIMIT: usize = 256 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Secrets {
    version: u8,
    keys: BTreeMap<String, String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Apply {
    #[serde(rename = "request_id")]
    _request_id: String,
    expected_revision: u64,
    platform: String,
    enabled: bool,
    #[serde(default)]
    settings: BTreeMap<String, Value>,
    #[serde(default)]
    secrets: BTreeMap<String, String>,
}

fn field(name: &str) -> &'static str {
    if name == "telegram" {
        "bot_token"
    } else {
        "app_secret"
    }
}

fn alias(name: &str) -> String {
    format!("{}_{}", name, field(name)).to_ascii_uppercase()
}

fn defaults(name: &str) -> Value {
    match name {
        "telegram" => json!({"enabled":false}),
        "qq_official" => json!({"enabled":false,"app_id":"","sandbox":false}),
        _ => json!({"enabled":false,"app_id":""}),
    }
}

fn revision(config: Option<&[u8]>, secrets: Option<&[u8]>) -> u64 {
    if config.is_none() && secrets.is_none() {
        return 0;
    }
    let mut hash = Sha256::new();
    hash.update(Sha256::digest(config.unwrap_or_default()));
    hash.update(Sha256::digest(secrets.unwrap_or_default()));
    (hash.finalize()[..7]
        .iter()
        .fold(0_u64, |n, b| (n << 8) | u64::from(*b))
        >> 4)
        + 1
}

fn snapshot(root: &Root, path: &str) -> Result<Option<Snapshot>> {
    let file = if path == CONFIG {
        root.snapshot_optional(path)
    } else {
        root.private_snapshot_optional(path)
    }
    .map_err(|_| "precondition_failed")?;
    if file.as_ref().is_some_and(|s| s.data.len() > LIMIT) {
        return Err("validation_error".into());
    }
    Ok(file)
}

fn valid_key(name: &str, value: &str) -> bool {
    (1..=128).contains(&name.len())
        && name.starts_with(|c: char| c.is_ascii_uppercase())
        && name
            .bytes()
            .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == b'_')
        && !value.trim().is_empty()
        && value.chars().count() <= 8192
        && !value.contains(['\n', '\r'])
}

struct Bundle {
    config: Option<Snapshot>,
    secrets: Option<Snapshot>,
    sections: BTreeMap<String, Value>,
    keys: BTreeMap<String, String>,
    revision: u64,
}

impl Bundle {
    fn read(root: &Root) -> Result<Self> {
        let config = snapshot(root, CONFIG)?;
        let secrets = snapshot(root, KEYS)?;
        let raw = config.as_ref().map(|s| s.data.as_slice());
        let private = secrets.as_ref().map(|s| s.data.as_slice());
        let revision = revision(raw, private);
        let text = std::str::from_utf8(raw.unwrap_or_default()).map_err(|_| "validation_error")?;
        let sections: BTreeMap<String, Value> =
            toml::from_str(text).map_err(|_| "validation_error")?;
        for (name, section) in &sections {
            let schema = defaults(name);
            let fields = section.as_object().ok_or("validation_error")?;
            if !NAMES.contains(&name.as_str())
                || fields.len() != schema.as_object().unwrap().len()
                || fields.iter().any(|(k, v)| {
                    schema[k].is_null()
                        || !(v.is_string() && schema[k].is_string()
                            || v.is_boolean() && schema[k].is_boolean())
                })
            {
                return Err("validation_error".into());
            }
        }
        let keys = if let Some(bytes) = private {
            let body: Secrets = serde_json::from_slice(bytes).map_err(|_| "validation_error")?;
            if body.version != 1 || body.keys.iter().any(|(k, v)| !valid_key(k, v)) {
                return Err("validation_error".into());
            }
            body.keys
        } else {
            BTreeMap::new()
        };
        Ok(Self {
            config,
            secrets,
            sections,
            keys,
            revision,
        })
    }

    fn update(&mut self, request: Apply) -> Result<()> {
        if request.expected_revision != self.revision {
            return Err("version_conflict".into());
        }
        let name = request.platform.as_str();
        if !NAMES.contains(&name) {
            return Err("validation_error".into());
        }
        let entry = self
            .sections
            .entry(name.into())
            .or_insert_with(|| defaults(name));
        entry["enabled"] = json!(request.enabled);
        for (key, value) in request.settings {
            let setting = match key.as_str() {
                "app_id" if name != "telegram" => {
                    json!(value.as_str().ok_or("validation_error")?.trim())
                }
                "sandbox" if name == "qq_official" && value.is_boolean() => value,
                _ => return Err("validation_error".into()),
            };
            entry[key] = setting;
        }
        let key = alias(name);
        for (property, value) in request.secrets {
            if property != field(name) {
                return Err("validation_error".into());
            }
            if value.is_empty() {
                self.keys.remove(&key);
            } else if valid_key(&key, &value) {
                self.keys.insert(key.clone(), value);
            } else {
                return Err("validation_error".into());
            }
        }
        let has_secret = self.keys.contains_key(&key);
        let has_id = entry["app_id"].as_str().is_some_and(|id| !id.is_empty());
        if (name != "telegram" && has_secret != has_id) || (request.enabled && !has_secret) {
            return Err("validation_error".into());
        }
        Ok(())
    }
}

/// The same list with how each platform is now.
pub(super) async fn connections(store: &Store, mut list: Value) -> Result<Value> {
    let found = crate::gateway::health::platforms(store).await?;
    for (name, entry) in list["platforms"].as_object_mut().into_iter().flatten() {
        if let Some(platform) = found.get(name) {
            entry["health"] = platform.detail()?;
        }
    }
    Ok(list)
}

pub(super) async fn list(db: &mut SqliteConnection, service: &Service) -> Result<Value> {
    if get(db, ACTIVE).await?.is_some() {
        return Err("configuration_unavailable".into());
    }
    let bundle = Bundle::read(&service.platforms)?;
    let mut entries = json!({});
    // Saving credentials here starts no gateway; how each one is comes from `connections`.
    let absent = json!({"enabled":false,"running":false,"healthy":null,"connected":false,
        "last_error_category":null,"last_success_at":null,"accounts":[]});
    for name in NAMES {
        let mut settings = bundle
            .sections
            .get(name)
            .cloned()
            .unwrap_or_else(|| defaults(name));
        let enabled = settings.as_object_mut().unwrap().remove("enabled");
        let saved = bundle.keys.contains_key(&alias(name));
        let configured = saved
            && (name == "telegram" || settings["app_id"].as_str().is_some_and(|s| !s.is_empty()));
        entries[name] = json!({"configured":configured,"enabled":enabled,"settings":settings,
            "saved_secrets":if saved {vec![field(name)]} else {vec![]},
            "apply_mode":"restart","health":absent});
    }
    let display = std::env::var_os("SNOWLUMA_VNC_HOST").is_some_and(|s| !s.is_empty());
    entries["qq"] =
        json!({"apply_mode":"restart","savable":false,"login_available":display,"health":absent});
    Ok(
        json!({"revision":bundle.revision,"writable_directory":service.platforms.writable()?,"platforms":entries}),
    )
}

fn digest(file: &Option<Snapshot>) -> Option<&str> {
    file.as_ref().map(|s| s.digest.as_str())
}

fn stage(
    root: &Root,
    file: &str,
    was: &Option<Snapshot>,
    content: Option<&[u8]>,
    id: &str,
) -> Result<Value> {
    let before = digest(was);
    let after = content.map(|bytes| format!("{:x}", Sha256::digest(bytes)));
    let temp = format!(".{file}.{id}.pending");
    if before != after.as_deref() {
        let bytes = content.ok_or("validation_error")?;
        if bytes.len() > LIMIT {
            return Err("validation_error".into());
        }
        if snapshot(root, &temp)?.is_none() {
            root.stage(&temp, bytes)?;
        }
        if digest(&snapshot(root, &temp)?) != after.as_deref() {
            return Err("state_mismatch".into());
        }
    }
    Ok(json!({"before":before,"after":after,"temp":temp}))
}

async fn publish(
    db: &mut SqliteConnection,
    root: &Root,
    actor: &Actor,
    request: &str,
) -> Result<Value> {
    let plan = get(db, ACTIVE).await?.ok_or("configuration_unavailable")?;
    if plan["receipt"] != receipt_key(actor, request) {
        return Err("state_mismatch".into());
    }
    for name in [KEYS, CONFIG] {
        let step = &plan[name];
        let current = snapshot(root, name)?;
        if json!(digest(&current)) == step["after"] {
            continue;
        }
        if json!(digest(&current)) != step["before"] {
            return Err("version_conflict".into());
        }
        let staged = step["temp"].as_str().ok_or("state_mismatch")?;
        if json!(digest(&snapshot(root, staged)?)) != step["after"] {
            return Err("state_mismatch".into());
        }
        root.replace(staged, name)?;
    }
    root.sync()?;
    let result = &plan["result"];
    if result["revision"] != Bundle::read(root)?.revision {
        return Err("version_conflict".into());
    }
    model_settled(db, actor, request, result).await?;
    sqlx::query("DELETE FROM core_meta WHERE key=?")
        .bind(ACTIVE)
        .execute(db)
        .await?;
    Ok(result.clone())
}

pub(super) async fn apply(
    db: &mut SqliteConnection,
    service: &Service,
    actor: &Actor,
    body: &Value,
) -> Result<Value> {
    let method = "platform.apply";
    let request: Apply = serde_json::from_value(body.clone()).map_err(|_| "validation_error")?;
    let id = operation(body)?;
    if let Some(prior) = previous(db, actor, method, body).await? {
        if prior["status"] == "succeeded" {
            return Ok(prior["result"].clone());
        }
        return publish(db, &service.platforms, actor, &id).await;
    }
    if get(db, ACTIVE).await?.is_some() || !service.platforms.writable()? {
        return Err("configuration_unavailable".into());
    }
    let mut bundle = Bundle::read(&service.platforms)?;
    let old_keys = bundle.keys.clone();
    bundle.update(request)?;
    let config = toml::to_string(&bundle.sections)
        .map_err(|_| "validation_error")?
        .into_bytes();
    let encoded = if old_keys == bundle.keys {
        bundle.secrets.as_ref().map(|s| s.data.clone())
    } else {
        Some(serde_json::to_vec(
            &json!({"version":1,"keys":bundle.keys}),
        )?)
    };
    let rev = revision(Some(&config), encoded.as_deref());
    let stage_id = crate::memory::scope::hash(&json!([actor.namespace, id, rev]));
    let settings = stage(
        &service.platforms,
        CONFIG,
        &bundle.config,
        Some(&config),
        &stage_id,
    )?;
    let secrets = stage(
        &service.platforms,
        KEYS,
        &bundle.secrets,
        encoded.as_deref(),
        &stage_id,
    )?;
    service.platforms.sync()?;
    let result = json!({"success":true,"resource_id":"platforms","revision":rev,
        "audit_id":crate::identity::new_id(db).await?,"operation":null,
        "effective_state":{"resource":"platforms","revision":rev,"status":"saved_pending_restart","apply_mode":"restart"}});
    model_prepared(
        db,
        actor,
        method,
        body,
        &json!({"prepared":true,"resource_id":"platforms"}),
    )
    .await?;
    let mut plan = json!({"receipt":receipt_key(actor, &id),"result":result});
    plan[CONFIG] = settings;
    plan[KEYS] = secrets;
    put(db, ACTIVE, &plan).await?;
    Ok(json!({"prepared":true}))
}
