//! Which profiles draw pictures: the operator's `image_generation` route, else a key that is
//! already there (upstream model_runtime/image_routes.py).
use super::{
    Service,
    catalog::Catalog,
    runtime::{Binding, Credentials},
};
use crate::{
    Result,
    model::drawing::{Connection, Route, vendors},
    runtime::main::Config,
    store::Store,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sqlx::SqliteConnection;
use std::{collections::BTreeMap, sync::Arc};

pub(super) const TASK: &str = "image_generation";
pub(super) const STORED: &str = "model-image-route";
/// The connection that describes new stickers for a main model that sees nothing, or null.
const SIGHT: &str = "model-vision-connection";
/// Vendors keep a drawing request open for up to ten minutes; one given up on is still billed.
const TIMEOUT_SECONDS: f64 = 600.0;

/// A profile's own TOML field: the fixed v4 profile document names none of the image ones.
fn own<'a>(profile: &'a Value, field: &str, allowed: &[&str]) -> Result<Option<&'a str>> {
    match profile.get(field) {
        None => Ok(None),
        Some(value) => value
            .as_str()
            .filter(|text| allowed.is_empty() || allowed.contains(text))
            .map(|text| Some(text).filter(|text| !text.is_empty()))
            .ok_or_else(|| "validation_error".into()),
    }
}

fn connection(
    catalog: &Catalog,
    configurations: &BTreeMap<String, Config>,
    id: &str,
    routed: bool,
) -> Result<Option<Connection>> {
    let raw = &catalog.raw["profiles"][id];
    let edit_model = own(raw, "image_edit_model", &[])?.map(str::to_owned);
    let aspect = own(raw, "image_aspect", &["square", "portrait", "landscape"])?.map(str::to_owned);
    let format = own(raw, "image_format", &["png", "jpeg", "webp"])?.map(str::to_owned);
    let auto = match raw.get("image_auto") {
        None => true,
        Some(value) => value.as_bool().ok_or("validation_error")?,
    };
    let cfg = configurations
        .get(&format!("profile:{id}"))
        .ok_or("validation_error")?;
    let binding = cfg.profile_binding.as_ref().ok_or("validation_error")?;
    let profile = &binding.profile;
    let keyed = cfg
        .credentials
        .as_ref()
        .is_some_and(|credentials| credentials.key.is_some());
    // A plan login is no permission to draw: OpenAI refuses pictures for a ChatGPT account.
    if own(raw, "oauth_account", &[])?.is_some() || !(routed || auto && keyed) {
        return Ok(None);
    }
    let base_url = profile["base_url"]
        .as_str()
        .unwrap_or_default()
        .trim_end_matches('/')
        .to_owned();
    let provider = profile["provider"].as_str().unwrap_or_default().to_owned();
    if base_url.is_empty() {
        return Ok(None);
    }
    let gemini = cfg.protocol.is_gemini();
    let vendor = vendors::documented(&base_url, &provider, gemini);
    let mut timeout = profile["timeout_seconds"]
        .as_f64()
        .ok_or("validation_error")?;
    let connect = profile["connect_timeout_seconds"].as_f64().unwrap_or(10.0);
    let model = if routed {
        cfg.model.clone()
    } else {
        // An unnamed key draws with its vendor's own model, or not at all.
        let Some(vendor) = vendor.filter(|vendor| !vendor.drawing.model.is_empty()) else {
            return Ok(None);
        };
        timeout = TIMEOUT_SECONDS;
        vendor.drawing.model.to_owned()
    };
    Ok(Some(Connection {
        id: id.into(),
        provider,
        base_url,
        model,
        edit_model,
        vendor: vendor.map(|vendor| vendor.name.to_owned()),
        gemini,
        aspect,
        format,
        timeout_seconds: timeout,
        connect_timeout_seconds: connect,
        credential: binding.credential_hash.clone(),
    }))
}

/// An enabled vision, embedding or speech key also draws, only at its own vendor's address.
fn auxiliary(
    service: &Service,
    catalog: &Catalog,
    keys: &BTreeMap<String, String>,
) -> Result<Vec<Connection>> {
    let mut found = Vec::new();
    for kind in ["vision", "embedding", "asr"] {
        let configured = &catalog.public[kind];
        let address = configured["base_url"]
            .as_str()
            .unwrap_or_default()
            .trim_end_matches('/');
        let Some(alias) = configured["api_key_env"]
            .as_str()
            .filter(|alias| !alias.is_empty() && configured["enabled"] != false)
        else {
            continue;
        };
        let Some((vendor, base_url)) = vendors::auxiliary(kind, address) else {
            continue;
        };
        let Some(key) = keys
            .get(alias)
            .cloned()
            .or_else(|| std::env::var(alias).ok())
            .filter(|key| !key.is_empty())
        else {
            continue;
        };
        found.push(Connection {
            id: format!("image.{kind}"),
            provider: vendor.name.into(),
            base_url,
            model: vendor.drawing.model.into(),
            edit_model: None,
            vendor: Some(vendor.name.into()),
            gemini: vendor.drawing.gemini,
            aspect: None,
            format: None,
            timeout_seconds: TIMEOUT_SECONDS,
            connect_timeout_seconds: 10.0,
            credential: service.retain(Credentials {
                key: Some(key),
                headers: BTreeMap::new(),
                missing: false,
            })?,
        });
    }
    Ok(found)
}

/// The `[vision]` connection as `host::stickers` uses it. Pictures of a chat go to the main model itself.
#[derive(Serialize, Deserialize)]
pub(crate) struct Sight {
    pub endpoint: String,
    pub model: String,
    pub timeout_seconds: f64,
    pub credential: String,
}

impl Sight {
    /// This connection as a profile of its own, under what the main model's settings allow.
    pub(crate) fn over(self, main: &Config, credentials: Arc<Credentials>) -> Config {
        let mut cfg = main.clone();
        cfg.profile_task = None;
        cfg.protocol = crate::model::wire::Protocol::Chat;
        cfg.endpoint = self.endpoint;
        cfg.model = self.model;
        cfg.key_env = None;
        cfg.tool_choice = None;
        cfg.reasoning_effort = None;
        cfg.messages_thinking = false;
        cfg.thinking_budget = None;
        cfg.gemini_mixed_tools = false;
        cfg.native_web_search = false;
        cfg.vision_input = true;
        cfg.max_input_tokens = None;
        cfg.context_window = None;
        cfg.max_output = 8192;
        cfg.pinned_contract = None;
        cfg.credentials = Some(credentials);
        cfg.profile_binding = Some(Binding {
            id: "vision".into(),
            profile: serde_json::json!({"id":"vision","provider":"vision","model":cfg.model,"timeout_seconds":self.timeout_seconds}),
            credential_hash: self.credential,
            search_profile: None,
            fallbacks: vec![],
        });
        cfg
    }
}

/// None unless it is switched on, complete, and its key is there.
fn seeing(
    service: &Service,
    catalog: &Catalog,
    keys: &BTreeMap<String, String>,
) -> Result<Option<Sight>> {
    let mut vision = &catalog.public["vision"];
    // As the original: a file without the section leaves it to the settings.
    if let (true, Some(set)) = (vision.is_null(), &crate::settings::get().vision.connection) {
        vision = set;
    }
    let text = |field: &str| vision[field].as_str().filter(|text| !text.is_empty());
    let (Some(base), Some(model)) = (text("base_url"), text("model")) else {
        return Ok(None);
    };
    if vision["enabled"] == false
        || text("protocol").is_some_and(|protocol| protocol != "chat_completions")
        || !service.baseline.allow_remote && !local(base)
    {
        return Ok(None);
    }
    let key = text("api_key_env").map(|alias| {
        keys.get(alias)
            .cloned()
            .or_else(|| std::env::var(alias).ok())
            .filter(|key| !key.is_empty())
    });
    // A key that is named and missing is no connection; one that is not named needs none.
    if key == Some(None) {
        return Ok(None);
    }
    let base = base.trim_end_matches('/');
    Ok(Some(Sight {
        endpoint: format!(
            "{}/chat/completions",
            base.strip_suffix("/chat/completions").unwrap_or(base)
        ),
        model: model.into(),
        timeout_seconds: vision["timeout_seconds"]
            .as_f64()
            .filter(|n| n.is_finite() && *n > 0.0 && *n <= 86400.0)
            .unwrap_or(120.0),
        credential: service.retain(Credentials {
            key: key.flatten(),
            headers: BTreeMap::new(),
            missing: false,
        })?,
    }))
}

/// Keeps what this model file draws and sees with, in the transaction that loads it.
pub(super) async fn store_loaded(
    db: &mut SqliteConnection,
    service: &Service,
    catalog: &Catalog,
    keys: &BTreeMap<String, String>,
    configurations: &BTreeMap<String, Config>,
) -> Result<()> {
    let drawing = compile(service, catalog, keys, configurations)?;
    super::put(db, STORED, &serde_json::to_string(&drawing)?).await?;
    let sight = seeing(service, catalog, keys)?;
    super::put(db, SIGHT, &serde_json::to_string(&sight)?).await
}

pub(crate) async fn sight(conn: &mut SqliteConnection) -> Result<Option<Sight>> {
    let value: Option<String> = sqlx::query_scalar("SELECT value FROM core_meta WHERE key=?")
        .bind(SIGHT)
        .fetch_optional(conn)
        .await?;
    Ok(match value {
        Some(value) => serde_json::from_str(&value)?,
        None => None,
    })
}

fn local(url: &str) -> bool {
    reqwest::Url::parse(url).is_ok_and(|url| {
        url.scheme() == "http"
            && url
                .host_str()
                .and_then(|h| h.trim_matches(['[', ']']).parse::<std::net::IpAddr>().ok())
                .is_some_and(|ip| ip.is_loopback())
    })
}

pub(super) fn compile(
    service: &Service,
    catalog: &Catalog,
    keys: &BTreeMap<String, String>,
    configurations: &BTreeMap<String, Config>,
) -> Result<Route> {
    let head = catalog.public["routes"][TASK].as_str();
    let ids: Vec<&str> = if let Some(head) = head {
        std::iter::once(head)
            .chain(
                catalog
                    .fallbacks
                    .get(TASK)
                    .into_iter()
                    .flatten()
                    .map(String::as_str),
            )
            .collect()
    } else {
        // The chat profile first, then the file's own order.
        let main = catalog.public["routes"]["chat_agent"]
            .as_str()
            .unwrap_or_default();
        let named = catalog
            .original
            .get("profiles")
            .and_then(toml_edit::Item::as_table_like)
            .ok_or("validation_error")?;
        std::iter::once(main)
            .chain(named.iter().map(|(id, _)| id).filter(|id| *id != main))
            .collect()
    };
    let mut connections = Vec::new();
    for id in ids {
        connections.extend(connection(catalog, configurations, id, head.is_some())?);
    }
    if head.is_none() {
        connections.extend(auxiliary(service, catalog, keys)?);
    }
    // A key drawing where Main itself may not call would leave the operator's network choice.
    if !service.baseline.allow_remote {
        connections.retain(|connection| local(&connection.base_url));
    }
    Ok(Route {
        head: head.map(str::to_owned),
        connections,
    })
}

/// The loaded route. A deployment without a model file has none.
pub(crate) async fn current(store: &Store) -> Result<Route> {
    if store.profile_files.is_none() {
        return Ok(Route::default());
    }
    let value: Option<String> = sqlx::query_scalar("SELECT value FROM core_meta WHERE key=?")
        .bind(STORED)
        .fetch_optional(store.readers())
        .await?;
    Ok(match value {
        Some(value) => serde_json::from_str(&value)?,
        None => Route::default(),
    })
}

/// The key and headers one connection was compiled with, while this process still holds them.
pub(crate) fn credentials(store: &Store, connection: &Connection) -> Option<Arc<Credentials>> {
    held(store, &connection.credential)
}

pub(crate) fn held(store: &Store, credential: &str) -> Option<Arc<Credentials>> {
    store
        .profile_files
        .as_ref()?
        .credentials
        .read()
        .ok()?
        .get(credential)
        .cloned()
}

#[cfg(test)]
mod tests {
    use super::super::{catalog, runtime};
    use super::*;

    fn compiled(edit: impl Fn(String) -> String) -> Result<Route> {
        let data = std::env::temp_dir().join(format!(
            "yuki-images-{}-{:?}",
            std::process::id(),
            std::thread::current().id()
        ));
        std::fs::create_dir_all(&data)?;
        let baseline: Config = serde_json::from_value(serde_json::json!({
            "model":"before","endpoint":"http://127.0.0.1:1/v1/chat/completions","name":"Yuki",
            "merge_ms":0,"max_input_units":200000,"max_output":128,"root_slots":5,"allow_remote":true}))?;
        let service = Service::open(&data, &data.join("models.toml"), None, baseline)?;
        let keys = BTreeMap::from([("MODEL_TEST_KEY".to_owned(), "secret".to_owned())]);
        let catalog = Catalog::parse(&edit(catalog::ORIGINAL.to_owned()))?;
        let configurations = runtime::compile(&service, &catalog, &keys)?;
        let route = compile(&service, &catalog, &keys, &configurations);
        std::fs::remove_dir_all(&data)?;
        route
    }

    #[test]
    fn an_unrouted_key_draws_with_its_vendors_model() {
        // The fixture vendor has no picture API.
        assert!(compiled(|text| text).unwrap().connections.is_empty());
        let openai = |text: String| text.replace("provider = 'fixture'", "provider = 'openai'");
        let route = compiled(openai).unwrap();
        assert_eq!(route.head, None);
        assert_eq!(route.connections[0].model, "gpt-image-2.6-flare");
        assert_eq!(route.connections[0].timeout_seconds, TIMEOUT_SECONDS);
        // The operator may keep a key out of drawing.
        let kept = compiled(|text| {
            openai(text).replace(
                "operator_extension = 'retain this unknown field'",
                "image_auto = false",
            )
        });
        assert!(kept.unwrap().connections.is_empty());
        let plan = compiled(|text| {
            openai(text).replace(
                "operator_extension = 'retain this unknown field'",
                "oauth_account = 'main'",
            )
        });
        assert!(plan.unwrap().connections.is_empty());
    }

    #[test]
    fn an_explicit_route_draws_with_the_named_model() {
        let route = compiled(|text| {
            text.replace(
                "operator_extension = 'retain this unknown field'",
                "image_edit_model = 'editor'\nimage_aspect = 'portrait'",
            ) + "image_generation = 'primary'\n"
        })
        .unwrap();
        assert_eq!(route.head.as_deref(), Some("primary"));
        let drawing = &route.connections[0];
        assert_eq!(drawing.model, "before");
        assert_eq!(drawing.edit_model.as_deref(), Some("editor"));
        assert_eq!(drawing.aspect.as_deref(), Some("portrait"));
        assert_eq!(drawing.vendor, None);
        assert!(compiled(|text| text + "image_generation = 'missing'\n").is_err());
    }
}
