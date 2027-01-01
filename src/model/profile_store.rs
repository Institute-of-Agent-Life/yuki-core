mod boot;
mod catalog;
pub(crate) mod deployment;
mod files;
pub(crate) mod http;
pub(crate) mod images;
pub(crate) mod legacy;
pub(crate) mod probe;
mod recovery;
pub(crate) mod runtime;
pub(crate) mod wire;

use crate::{
    Result,
    identity::new_id,
    media::blob::Root,
    operator::config::{self, Actor, Authority},
    store::{Mutation, Store},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::{
    path::{Path, PathBuf},
    sync::Arc,
};

/// The memory routes whose profile cannot answer them, and what it lacks.
pub(crate) fn lacking(public: &Value) -> Value {
    json!(catalog::lacking(public))
}

pub(crate) fn task_supported(task: &str) -> bool {
    catalog::TASKS.contains(&task)
}

/// The vendors a new connection may start from.
pub(crate) fn presets() -> Result<Vec<Value>> {
    let presets = &catalog::metadata()?["provider_presets"];
    Ok(presets.as_array().cloned().unwrap_or_default())
}

/// The wire options a profile sends with, its vendor's own unless it sets them.
pub(crate) fn options(profile: &Value) -> Result<Value> {
    runtime::options(profile)
}

pub(crate) struct Service {
    root: Root,
    filename: String,
    target: String,
    operators: Option<PathBuf>,
    baseline: crate::runtime::main::Config,
    allow_native: Option<bool>,
    /// Whether an Agent profile without a search connection searches with its own model.
    own_search: bool,
    connections_suspended: bool,
    boot_revision: std::sync::RwLock<Option<u64>>,
    credentials: std::sync::RwLock<std::collections::BTreeMap<String, Arc<runtime::Credentials>>>,
    /// The chat edits this process is making now, by request ID.
    live: std::sync::Mutex<std::collections::BTreeSet<String>>,
}

pub(crate) enum Request {
    /// End what an earlier process left half done, before the file is read.
    Recover,
    /// The log no longer has what the recovery took out of the records.
    Cut,
    /// End the chat edit of this request, which did not come to its end.
    Left(String),
    /// What the chat edit of this request came to, or nothing when it is still to be made.
    Resume(Authority, String),
    Start,
    Read(Authority),
    /// The view with the whole file, header material left out.
    Raw(Authority),
    Prepare(Authority, Value),
    /// Changes at named places of the file, each with the value it replaces.
    Edit(Authority, Value),
    Secret(Authority, Value),
    Commit(Authority, String),
    Receipt(Authority, String),
    ProbeAuth(Authority),
}

#[derive(Serialize, Deserialize)]
struct Record {
    version: u32,
    target: String,
    digest: String,
    actor: String,
    source_person: Option<String>,
    /// The request of a chat edit, and its answer. Nobody sends that request again by hand, so what is left
    /// of it is ended here; every other save waits for its own sender.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    chat: Option<Chat>,
    plan: Option<files::Plan>,
    configurations: std::collections::BTreeMap<String, crate::runtime::main::Config>,
    connections: String,
    receipt: Value,
}

#[derive(Serialize, Deserialize)]
struct Chat {
    request: String,
    answer: Value,
}

impl Service {
    /// Keeps a credential for this process and returns the hash stored configurations name it by.
    fn retain(&self, credentials: runtime::Credentials) -> Result<String> {
        let hash = digest(&serde_json::to_vec(&credentials)?);
        self.credentials
            .write()
            .map_err(|_| "configuration_unavailable")?
            .insert(hash.clone(), Arc::new(credentials));
        Ok(hash)
    }
    /// Whether a text holds a configured model key, saved here or named from the environment.
    pub(crate) fn quotes_key(&self, text: &str) -> Result<bool> {
        let bundle = files::Bundle::read(&self.root, &self.filename)?;
        let named = match &bundle.configuration {
            Some(found) => files::referenced_keys(
                &catalog::Catalog::parse(std::str::from_utf8(&found.data)?)?.public,
            ),
            None => Default::default(),
        };
        Ok(bundle
            .keys
            .values()
            .cloned()
            .chain(named.iter().filter_map(|name| std::env::var(name).ok()))
            .any(|value| !value.trim().is_empty() && text.contains(&value)))
    }
    pub(crate) fn connections_suspended(&self) -> bool {
        self.connections_suspended
    }

    pub(crate) fn open(
        data: &Path,
        path: &Path,
        operators: Option<&Path>,
        baseline: crate::runtime::main::Config,
    ) -> Result<Arc<Self>> {
        let path = if path.is_absolute() {
            path.to_owned()
        } else {
            data.join(path)
        };
        let parent = path
            .parent()
            .ok_or("configuration_unavailable")?
            .canonicalize()?;
        let filename = path
            .file_name()
            .and_then(|s| s.to_str())
            .ok_or("configuration_unavailable")?
            .to_owned();
        let target = parent.join(&filename).to_string_lossy().into_owned();
        #[cfg(windows)]
        let target = target.to_lowercase();
        Ok(Arc::new(Self {
            root: Root::open(&parent)?,
            filename,
            target,
            baseline,
            allow_native: None,
            own_search: false,
            connections_suspended: false,
            boot_revision: Default::default(),
            credentials: Default::default(),
            live: Default::default(),
            operators: operators.map(|path| {
                if path.is_absolute() {
                    path.to_owned()
                } else {
                    data.join(path)
                }
            }),
        }))
    }
}

fn request_id(body: &Value) -> Result<String> {
    let id = body["request_id"]
        .as_str()
        .ok_or("validation_error")?
        .to_ascii_lowercase();
    crate::host::personal::credentials::uuid(&id)?;
    Ok(id)
}

fn key(actor: &Actor, id: &str) -> String {
    format!(
        "model-profile-operation:{}",
        crate::memory::scope::hash(&json!([actor.namespace, id]))
    )
}

async fn read_record(db: &mut SqliteConnection, key: &str) -> Result<Option<Record>> {
    let value: Option<String> = sqlx::query_scalar("SELECT value FROM core_meta WHERE key=?")
        .bind(key)
        .fetch_optional(db)
        .await?;
    // Version 1 kept the bytes of an open save. A start turns those into staged files.
    let record: Option<Record> = value
        .as_deref()
        .map(serde_json::from_str)
        .transpose()
        .map_err(|_| "original_configuration_operation_unavailable")?;
    if record
        .as_ref()
        .is_some_and(|record| !matches!(record.version, 1 | 2))
    {
        return Err("original_configuration_operation_unavailable".into());
    }
    Ok(record)
}

async fn store_record(db: &mut SqliteConnection, key: &str, record: &Record) -> Result<()> {
    sqlx::query("INSERT INTO core_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,revision=core_meta.revision+1")
        .bind(key).bind(serde_json::to_string(record)?).execute(db).await?;
    Ok(())
}

#[derive(Clone, Copy, PartialEq)]
enum Kind {
    Models,
    Secret,
    Edit,
}
impl Kind {
    fn of(request: &Request) -> Self {
        match request {
            Request::Secret(..) => Self::Secret,
            Request::Edit(..) => Self::Edit,
            _ => Self::Models,
        }
    }
    fn method(self) -> &'static str {
        if self == Self::Secret {
            "model.secret"
        } else {
            "model.apply"
        }
    }
}

async fn prepare(
    db: &mut SqliteConnection,
    service: &Service,
    actor: &Actor,
    body: &Value,
    kind: Kind,
) -> Result<Value> {
    let secret = kind == Kind::Secret;
    if kind != Kind::Edit {
        catalog::validate(if secret { "SecretBody" } else { "ModelsBody" }, body)?;
    }
    let id = request_id(body)?;
    let mut canonical = body.clone();
    canonical["request_id"] = json!(id);
    let digest = crate::memory::scope::hash(&if kind == Kind::Edit {
        json!(["edit", canonical])
    } else {
        json!([secret, canonical])
    });
    let control_body = canonical.clone();
    let key = key(actor, &id);
    if let Some(original) = read_record(db, &key).await? {
        if original.digest != digest {
            return Err("request_conflict".into());
        }
        return Ok(json!({"request_id":id,"complete":original.plan.is_none()}));
    }
    recovery::abandoned(db, service).await?;
    if sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT 1 FROM core_meta WHERE key='model-profile-active-operation')",
    )
    .fetch_one(&mut *db)
    .await?
    {
        return Err("version_conflict".into());
    }
    if !service.root.writable()? {
        return Err("configuration_not_writable".into());
    }
    let bundle = files::Bundle::read(&service.root, &service.filename)?;
    if secret {
        let snapshot = bundle
            .configuration
            .as_ref()
            .ok_or("configuration_unavailable")?;
        let document = catalog::Catalog::parse(std::str::from_utf8(&snapshot.data)?)?.public;
        let name = canonical["name"]
            .as_str()
            .ok_or("validation_error")?
            .to_owned();
        canonical = json!({"request_id":id,"expected_revision":canonical["expected_revision"],
            "document":document,"api_keys":{name:canonical["value"]}});
    }
    let plan = if kind == Kind::Edit {
        bundle.edit(&canonical)?
    } else {
        bundle.prepare(&canonical)?
    };
    let catalog = catalog::Catalog::parse(std::str::from_utf8(&plan.configuration)?)?;
    let before = bundle
        .configuration
        .as_ref()
        .and_then(|snapshot| std::str::from_utf8(&snapshot.data).ok())
        .and_then(|text| catalog::Catalog::parse(text).ok());
    if catalog::newly_lacking(before.as_ref().map(|old| &old.public), &catalog.public) {
        return Err("validation_error".into());
    }
    let keys = files::keys(plan.secrets.as_deref())?;
    let configurations = runtime::compile(service, &catalog, &keys)?;
    images::compile(service, &catalog, &keys, &configurations)?;
    let connections = connection_identity(&catalog.public, &keys);
    let audit = new_id(db).await?;
    let mut answer = control_body["answer"].clone();
    if kind == Kind::Edit && answer["detail"].is_array() {
        for (index, whole) in catalog.added(&answer["detail"]) {
            answer["detail"][index]["whole"] = json!(whole);
        }
    }
    let record = Record {
        version: 2,
        target: service.target.clone(),
        digest,
        actor: actor.namespace.clone(),
        source_person: actor.source_person.clone(),
        chat: (kind == Kind::Edit).then(|| Chat {
            request: id.clone(),
            answer,
        }),
        plan: Some(plan.plan()),
        configurations,
        connections,
        receipt: json!({"success":false,"resource_id":"model_profiles","revision":bundle.revision,
            "audit_id":audit,"effective_state":{"status":"prepared"},"operation":null}),
    };
    store_record(db, &key, &record).await?;
    crate::operator::domain::model_prepared(
        db,
        actor,
        kind.method(),
        &control_body,
        &record.receipt,
    )
    .await?;
    sqlx::query("INSERT INTO core_meta(key,value) VALUES('model-profile-active-operation',?)")
        .bind(&key)
        .execute(db)
        .await?;
    // Last: whatever fails above leaves no file, and a transaction that fails after this leaves two that
    // the next start removes.
    if let Err(error) = plan.stage(&service.root, &key) {
        files::discard(&service.root, &key)?;
        return Err(error);
    }
    Ok(json!({"request_id":id,"complete":false}))
}

fn digest(bytes: &[u8]) -> String {
    use sha2::{Digest, Sha256};
    format!("{:x}", Sha256::digest(bytes))
}

fn replace_part(
    root: &Root,
    name: &str,
    staged: &str,
    before: Option<&str>,
    after: Option<&str>,
) -> Result<()> {
    let current = root.snapshot_optional(name)?;
    let current = current.as_ref().map(|snapshot| snapshot.digest.as_str());
    if current == after {
        return Ok(());
    }
    if current != before {
        return Err("version_conflict".into());
    }
    let staging = root
        .private_snapshot_optional(staged)?
        .ok_or("original_configuration_operation_unavailable")?;
    if Some(staging.digest.as_str()) != after {
        return Err("precondition_failed".into());
    }
    root.replace(staged, name)
}

async fn commit(
    db: &mut SqliteConnection,
    service: &Service,
    actor: &Actor,
    id: &str,
) -> Result<Value> {
    crate::host::personal::credentials::uuid(id)?;
    let key = key(actor, id);
    let record = read_record(db, &key).await?.ok_or("not_found")?;
    if record.plan.is_none() {
        return Ok(record.receipt);
    }
    finish(db, service, actor, &key, id, record).await
}

/// Put the staged files of an open save in place, whichever of them already are, and settle its receipts.
async fn finish(
    db: &mut SqliteConnection,
    service: &Service,
    actor: &Actor,
    key: &str,
    id: &str,
    mut record: Record,
) -> Result<Value> {
    let plan = record
        .plan
        .as_ref()
        .ok_or("original_configuration_operation_unavailable")?;
    if record.target != service.target {
        return Err("original_configuration_operation_unavailable".into());
    }
    let active: Option<String> = sqlx::query_scalar(
        "SELECT value FROM core_meta WHERE key='model-profile-active-operation'",
    )
    .fetch_optional(&mut *db)
    .await?;
    if active.as_deref() != Some(key) {
        return Err("original_configuration_operation_unavailable".into());
    }
    let current = files::Bundle::read(&service.root, &service.filename)?;
    for (current, before, after) in [
        (
            current.configuration.as_ref().map(|s| s.digest.as_str()),
            plan.before_configuration.as_deref(),
            Some(plan.configuration.as_str()),
        ),
        (
            current.secrets.as_ref().map(|s| s.digest.as_str()),
            plan.before_secrets.as_deref(),
            plan.secrets.as_deref(),
        ),
    ] {
        if current != before && current != after {
            return Err("version_conflict".into());
        }
    }
    let [staged_secret, staged_configuration] = files::staged(key);
    replace_part(
        &service.root,
        files::SECRET_FILE,
        &staged_secret,
        plan.before_secrets.as_deref(),
        plan.secrets.as_deref(),
    )?;
    #[cfg(test)]
    crate::store::tests::commit_barrier("profile-secret-renamed").await;
    replace_part(
        &service.root,
        &service.filename,
        &staged_configuration,
        plan.before_configuration.as_deref(),
        Some(&plan.configuration),
    )?;
    #[cfg(test)]
    crate::store::tests::commit_barrier("profile-config-renamed").await;
    let applied = files::Bundle::read(&service.root, &service.filename)?;
    if applied.revision != plan.revision {
        return Err("precondition_failed".into());
    }
    record.receipt["success"] = json!(true);
    record.receipt["revision"] = json!(applied.revision);
    let loaded: String =
        sqlx::query_scalar("SELECT value FROM core_meta WHERE key='model-profile-connections'")
            .fetch_one(&mut *db)
            .await?;
    let catalog = catalog::Catalog::parse(std::str::from_utf8(
        &applied
            .configuration
            .as_ref()
            .ok_or("configuration_unavailable")?
            .data,
    )?)?;
    let compiled = runtime::compile(service, &catalog, &applied.keys);
    let hot = !service.connections_suspended
        && loaded == record.connections
        && compiled.as_ref().is_ok_and(|cfg| {
            crate::memory::scope::hash(&json!(cfg))
                == crate::memory::scope::hash(&json!(record.configurations))
        });
    if hot {
        put(
            db,
            "model-profile-routes",
            &serde_json::to_string(&record.configurations)?,
        )
        .await?;
        put(
            db,
            "model-profile-current",
            &serde_json::to_string(&record.configurations["chat_agent"])?,
        )
        .await?;
        // The recorded configurations were read back without their keys; these hold them.
        images::store_loaded(db, service, &catalog, &applied.keys, &compiled?).await?;
        put(
            db,
            "model-profile-loaded-revision",
            &applied.revision.to_string(),
        )
        .await?;
    }
    record.receipt["effective_state"] = json!({"resource":"model_profiles","revision":applied.revision,
        "status":if hot {"applied"} else {"saved_pending_restart"},
        "apply_mode":if hot {"hot_reload"} else {"restart"}});
    record.plan = None;
    record.version = 2;
    files::discard(&service.root, key)?;
    store_record(db, key, &record).await?;
    crate::operator::domain::model_settled(db, actor, id, &record.receipt).await?;
    sqlx::query("DELETE FROM core_meta WHERE key='model-profile-active-operation' AND value=?")
        .bind(key)
        .execute(db)
        .await?;
    Ok(record.receipt)
}

fn permission(request: &Request) -> Option<(&Authority, &'static str)> {
    Some(match request {
        Request::Read(authority) | Request::Raw(authority) | Request::Receipt(authority, _) => {
            (authority, config::READ_MODELS)
        }
        Request::Prepare(authority, _)
        | Request::Edit(authority, _)
        | Request::Secret(authority, _)
        | Request::Commit(authority, _)
        | Request::Resume(authority, _)
        | Request::ProbeAuth(authority) => (authority, config::WRITE_MODELS),
        Request::Start | Request::Recover | Request::Cut | Request::Left(_) => return None,
    })
}

pub(crate) async fn apply(
    db: &mut SqliteConnection,
    service: &Service,
    request: &Request,
) -> Result<Value> {
    let Some((authority, capability)) = permission(request) else {
        return match request {
            Request::Recover => recovery::start(db, service).await,
            Request::Cut => {
                recovery::cut(db).await?;
                Ok(Value::Null)
            }
            Request::Left(id) => {
                recovery::left(db, service, id).await?;
                Ok(Value::Null)
            }
            _ => start(db, service).await,
        };
    };
    let actor = config::authorize(db, service.operators.as_deref(), authority, capability).await?;
    let command = match request {
        Request::Prepare(_, body) | Request::Edit(_, body) | Request::Secret(_, body) => {
            let mut canonical = body.clone();
            canonical["request_id"] = json!(request_id(body)?);
            Some((Kind::of(request).method(), canonical))
        }
        _ => None,
    };
    if let Some((method, body)) = &command
        && let Some(old) =
            crate::operator::domain::receipts::begin(db, &actor, method, body).await?
    {
        return Ok(old);
    }
    let result = async {
        match request {
            Request::Read(_) => view(db, service).await,
            Request::ProbeAuth(_) => Ok(json!({"authorized":true})),
            Request::Raw(_) => raw(db, service).await,
            Request::Prepare(_, body) | Request::Edit(_, body) | Request::Secret(_, body) => {
                prepare(db, service, &actor, body, Kind::of(request)).await
            }
            Request::Commit(_, id) => commit(db, service, &actor, id).await,
            Request::Receipt(_, id) => {
                crate::host::personal::credentials::uuid(id)?;
                Ok(read_record(db, &key(&actor, id))
                    .await?
                    .ok_or("not_found")?
                    .receipt)
            }
            Request::Resume(_, id) => {
                recovery::left(db, service, id).await?;
                Ok(match read_record(db, &key(&actor, id)).await? {
                    Some(Record {
                        plan: None,
                        chat: Some(chat),
                        receipt,
                        ..
                    }) => json!({"answer":chat.answer,"receipt":receipt}),
                    _ => Value::Null,
                })
            }
            Request::Start | Request::Recover | Request::Cut | Request::Left(_) => unreachable!(),
        }
    }
    .await;
    if let Some((method, body)) = &command {
        return crate::operator::domain::receipts::finish(db, &actor, method, body, result).await;
    }
    result
}

async fn put(db: &mut SqliteConnection, key: &str, value: &str) -> Result<()> {
    sqlx::query("INSERT INTO core_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,revision=core_meta.revision+1")
        .bind(key).bind(value).execute(db).await?;
    Ok(())
}

fn connection_identity(
    document: &Value,
    keys: &std::collections::BTreeMap<String, String>,
) -> String {
    let mut connections = serde_json::Map::new();
    for name in [
        "embedding",
        "vision",
        "asr",
        "search",
        "semantic_observation",
    ] {
        let connection = &document[name];
        let mut secret_hashes = serde_json::Map::new();
        for alias in files::referenced_keys(&json!({name:connection})) {
            let secret = keys
                .get(&alias)
                .cloned()
                .or_else(|| std::env::var(&alias).ok())
                .unwrap_or_default();
            secret_hashes.insert(alias, json!(digest(secret.as_bytes())));
        }
        connections.insert(name.into(), json!([connection, secret_hashes]));
    }
    crate::memory::scope::hash(&json!(connections))
}

async fn start(db: &mut SqliteConnection, service: &Service) -> Result<Value> {
    let bundle = files::Bundle::read(&service.root, &service.filename)?;
    if service
        .boot_revision
        .read()
        .map_err(|_| "configuration_unavailable")?
        .is_some_and(|revision| revision != bundle.revision)
    {
        return Err("configuration_changed_during_boot".into());
    }
    let pending: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM core_meta WHERE key='model-profile-active-operation')",
    )
    .fetch_one(&mut *db)
    .await?;
    if pending {
        // A partially renamed bundle cannot become a fresh runtime profile at boot.
        let exists: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM core_meta WHERE key='model-profile-current')",
        )
        .fetch_one(db)
        .await?;
        if !exists {
            return Err("original_configuration_operation_unavailable".into());
        }
        return Ok(json!({"status":"original_operation_pending"}));
    }
    let snapshot = bundle
        .configuration
        .as_ref()
        .ok_or("configuration_unavailable")?;
    let catalog = catalog::Catalog::parse(std::str::from_utf8(&snapshot.data)?)?;
    let cfg = runtime::compile(service, &catalog, &bundle.keys)?;
    put(
        db,
        "model-profile-current",
        &serde_json::to_string(&cfg["chat_agent"])?,
    )
    .await?;
    put(db, "model-profile-routes", &serde_json::to_string(&cfg)?).await?;
    images::store_loaded(db, service, &catalog, &bundle.keys, &cfg).await?;
    put(
        db,
        "model-profile-loaded-revision",
        &bundle.revision.to_string(),
    )
    .await?;
    put(
        db,
        "model-profile-connections",
        &connection_identity(&catalog.public, &bundle.keys),
    )
    .await?;
    Ok(json!({"status":"loaded"}))
}

async fn raw(db: &mut SqliteConnection, service: &Service) -> Result<Value> {
    let mut view = view(db, service).await?;
    if view["valid"] != true {
        return Err("configuration_unavailable".into());
    }
    let bundle = files::Bundle::read(&service.root, &service.filename)?;
    let snapshot = bundle.configuration.as_ref();
    let snapshot = snapshot.ok_or("configuration_unavailable")?;
    if view["revision"] != json!(bundle.revision) {
        return Err("version_conflict".into());
    }
    let mut document = catalog::Catalog::parse(std::str::from_utf8(&snapshot.data)?)?.raw;
    for profile in document["profiles"]
        .as_object_mut()
        .ok_or("validation_error")?
        .values_mut()
    {
        if let Some(fields) = profile.as_object_mut() {
            fields.remove("headers");
        }
    }
    view["raw"] = document;
    Ok(view)
}

async fn view(db: &mut SqliteConnection, service: &Service) -> Result<Value> {
    let bundle = files::Bundle::read(&service.root, &service.filename)?;
    let metadata = catalog::metadata()?;
    let loaded: String =
        sqlx::query_scalar("SELECT value FROM core_meta WHERE key='model-profile-loaded-revision'")
            .fetch_one(&mut *db)
            .await?;
    let mut view = json!({"file_id":"model_profiles","exists":bundle.configuration.is_some(),
        "revision":bundle.revision,"apply_mode":"hot_reload","matches_loaded":loaded == bundle.revision.to_string(),
        "semantic_matches_loaded":null,"semantic_valid":true,"semantic_providers":metadata["semantic_providers"],
        "provider_presets":metadata["provider_presets"],"task_requirements":metadata["task_requirements"],
        "writable_directory":service.root.writable()?,"missing_capabilities":{},"valid":false,"error_category":"validation_error"});
    let parsed = bundle
        .configuration
        .as_ref()
        .ok_or("configuration_unavailable")
        .and_then(|snapshot| std::str::from_utf8(&snapshot.data).map_err(|_| "validation_error"))
        .and_then(|text| catalog::Catalog::parse(text).map_err(|_| "validation_error"));
    let Ok(catalog) = parsed else {
        return Ok(view);
    };
    if runtime::validate_profiles(&catalog).is_err() {
        return Ok(view);
    }
    let connections: String =
        sqlx::query_scalar("SELECT value FROM core_meta WHERE key='model-profile-connections'")
            .fetch_one(&mut *db)
            .await?;
    let hot = connections == connection_identity(&catalog.public, &bundle.keys);
    view["apply_mode"] = json!(if hot { "hot_reload" } else { "restart" });
    // The optional semantic observer is owned by its installed runtime.
    // No observer has reported a loaded semantic configuration to this service yet.
    view["semantic_matches_loaded"] = Value::Null;
    view["valid"] = json!(true);
    view.as_object_mut().unwrap().remove("error_category");
    view["search_backend"] = catalog
        .public
        .get("search_backend")
        .cloned()
        .unwrap_or(json!("model"));
    view["profile_schema"] = metadata["profile_schema"].clone();
    view["connection_schemas"] = metadata["connection_schemas"].clone();
    view["tasks"] = json!(catalog::TASKS);
    // A purpose that needs no route of its own.
    view["optional_tasks"] = json!(["image_generation"]);
    let saved = |profiles: &Value| -> Vec<String> {
        profiles
            .as_object()
            .into_iter()
            .flat_map(|p| p.iter())
            .filter_map(|(name, profile)| {
                profile["api_key_env"]
                    .as_str()
                    .filter(|key| bundle.keys.contains_key(*key))
                    .map(|_| name.clone())
            })
            .collect()
    };
    view["saved_api_key_profiles"] = json!(saved(&catalog.public["profiles"]));
    view["saved_semantic_keys"] = json!(saved(
        &catalog.public["semantic_observation"]["connections"]
    ));
    view["saved_connection_keys"] = json!(
        ["embedding", "vision", "asr", "search"]
            .into_iter()
            .filter(
                |name| files::referenced_keys(&json!({*name:catalog.public[*name]}))
                    .iter()
                    .any(|key| bundle.keys.contains_key(key))
            )
            .collect::<Vec<_>>()
    );
    let resolved = catalog.public["profiles"].as_object().unwrap().iter().map(|(name,profile)| {
        let profile = runtime::resolve(profile)?;
        Ok((name.clone(),json!({"base_url":profile["base_url"],"model":profile["model"],"reasoning_effort":profile["reasoning_effort"]})))
    }).collect::<Result<serde_json::Map<String,Value>>>();
    view["resolved_profiles"] = resolved.map(Value::Object).unwrap_or(Value::Null);
    view["missing_capabilities"] = lacking(&catalog.public);
    view["document"] = catalog.public;
    catalog::validate("ValidModelBundle", &view)?;
    Ok(view)
}

#[derive(clap::Subcommand, Deserialize, Serialize)]
#[serde(tag = "method", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Action {
    Read,
    Apply {
        body: String,
    },
    Secret {
        body: String,
    },
    Receipt {
        request_id: String,
    },
    /// Each task's fallback chain and which of its profiles answered last.
    Fallbacks,
}

pub(crate) async fn save(store: &Store, authority: Authority, body: Value) -> Result<Value> {
    let prepared = invoke(store, Request::Prepare(authority.clone(), body)).await?;
    let id = prepared["request_id"]
        .as_str()
        .ok_or("original_configuration_operation_unavailable")?
        .to_owned();
    #[cfg(test)]
    crate::store::tests::commit_barrier("profile-prepared-before-rename").await;
    invoke(store, Request::Commit(authority, id)).await
}

/// Edits of one revision of the file for a chat message, saved as an Admin save is. One that cannot be
/// finished is ended here, so it never stands in the way of the next.
pub(crate) async fn edit(store: &Store, authority: Authority, body: Value) -> Result<Value> {
    let id = request_id(&body)?;
    let service = store
        .profile_files
        .clone()
        .ok_or("configuration_unavailable")?;
    let _live = recovery::Live::of(&service, &id)?;
    invoke(store, Request::Edit(authority.clone(), body)).await?;
    let saved = invoke(store, Request::Commit(authority, id.clone())).await;
    if saved.is_err() {
        // If this fails too, the next edit or the next start does it.
        let _ = invoke(store, Request::Left(id)).await;
    }
    saved
}

/// What an earlier run of this chat request saved, with the answer it had.
pub(crate) async fn resume(store: &Store, authority: Authority, id: String) -> Result<Value> {
    invoke(store, Request::Resume(authority, id)).await
}

/// At every start, whether a model file is configured or not: take the bytes an earlier version kept in the
/// database out of it, and cut the log that still has them.
pub(crate) async fn clear(data: &Path, file: Option<&Path>) -> Result<()> {
    let root = match file {
        Some(file) => {
            let file = data.join(file);
            let root = file.parent().map(Root::open).transpose();
            root.ok()
                .flatten()
                .filter(|root| root.writable().unwrap_or(false))
        }
        None => None,
    };
    recovery::clear(data, root.as_ref()).await
}

/// Before the file is read at a start: end what the last process left of a chat edit, take the bytes an
/// earlier version kept in the database out of it, and remove staged files that belong to no save.
pub(crate) async fn recover(store: &Store, data: &Path) -> Result<()> {
    if invoke(store, Request::Recover).await?["uncut"] == true {
        recovery::truncate(data).await?;
        invoke(store, Request::Cut).await?;
    }
    Ok(())
}

pub(crate) async fn save_secret(store: &Store, authority: Authority, body: Value) -> Result<Value> {
    let prepared = invoke(store, Request::Secret(authority.clone(), body)).await?;
    let id = prepared["request_id"]
        .as_str()
        .ok_or("original_configuration_operation_unavailable")?
        .to_owned();
    invoke(store, Request::Commit(authority, id)).await
}

pub(crate) async fn operator(store: &Store, action: Action) -> Result<Value> {
    match action {
        Action::Read => invoke(store, Request::Read(Authority::Os)).await,
        Action::Apply { body } => save(store, Authority::Os, serde_json::from_str(&body)?).await,
        Action::Secret { body } => {
            save_secret(store, Authority::Os, serde_json::from_str(&body)?).await
        }
        Action::Receipt { request_id } => {
            invoke(store, Request::Receipt(Authority::Os, request_id)).await
        }
        Action::Fallbacks => fallbacks(store).await,
    }
}

/// Which profiles each purpose is served by as they are loaded, the first asked first.
pub(crate) async fn running(store: &Store) -> Result<Value> {
    let routes: Option<String> =
        sqlx::query_scalar("SELECT value FROM core_meta WHERE key='model-profile-routes'")
            .fetch_optional(store.readers())
            .await?;
    let routes: std::collections::BTreeMap<String, crate::runtime::main::Config> = routes
        .as_deref()
        .map(serde_json::from_str)
        .transpose()?
        .unwrap_or_default();
    let mut shown = serde_json::Map::new();
    for (task, route) in routes {
        let Some(binding) = route
            .profile_binding
            .as_ref()
            .filter(|_| task_supported(&task))
        else {
            continue;
        };
        let mut chain = vec![binding.id.as_str()];
        chain.extend(
            binding
                .fallbacks
                .iter()
                .filter_map(|spare| spare.profile_binding.as_ref().map(|b| b.id.as_str())),
        );
        let chain = json!(chain);
        shown.insert(task, chain);
    }
    Ok(shown.into())
}

/// The per-task fallback fact (oracle #713: `model_fallback:{task}`), as the
/// watchdog and health read it. The latest answer counts for the task its
/// request served while the task still has the head that request was routed to, whatever became
/// of the profiles behind it (oracle latest_success_profile).
pub(crate) async fn fallbacks(store: &Store) -> Result<Value> {
    let routes: Option<String> =
        sqlx::query_scalar("SELECT value FROM core_meta WHERE key='model-profile-routes'")
            .fetch_optional(store.readers())
            .await?;
    let routes: std::collections::BTreeMap<String, crate::runtime::main::Config> = routes
        .as_deref()
        .map(serde_json::from_str)
        .transpose()?
        .unwrap_or_default();
    // Each answered attempt with the binding its request froze: Main pins its contract,
    // auxiliary calls and extraction keep their own copy.
    let answers = sqlx::query_as::<_, (Option<String>, Option<String>, Option<String>)>(
        "SELECT q.route_task,t.profile_id,coalesce(
            (SELECT json_extract(value,'$.profile_binding') FROM core_meta WHERE key='aux-model-profile:'||t.logical),
            (SELECT json_extract(task,'$.profile.profile_binding') FROM extraction_batches WHERE logical=t.logical),
            (SELECT json_extract(c.value,'$.profile_binding') FROM model_requests r JOIN activations a ON a.id=r.activation
               JOIN core_meta c ON c.key='model-profile-contract:'||a.profile_contract WHERE r.id=t.logical))
         FROM model_attempts t JOIN model_requests q ON q.id=t.logical
         WHERE t.state IN ('response','paired') ORDER BY t.received_at DESC,t.rowid DESC",
    )
    .fetch_all(store.readers())
    .await?;
    let answers = answers
        .into_iter()
        .filter_map(|(task, profile, binding)| {
            // An answer whose binding is not on record names no head.
            let head = binding
                .and_then(|binding| serde_json::from_str::<Value>(&binding).ok())
                .and_then(|binding| binding["id"].as_str().map(str::to_owned));
            Some((task?, profile.or_else(|| head.clone()), head))
        })
        .collect::<Vec<_>>();
    let mut facts = serde_json::Map::new();
    for (task, route) in routes {
        let Some(binding) = route
            .profile_binding
            .as_ref()
            .filter(|binding| task_supported(&task) && !binding.fallbacks.is_empty())
        else {
            continue;
        };
        let chain: Vec<&str> =
            std::iter::once(binding.id.as_str())
                .chain(binding.fallbacks.iter().filter_map(|fallback| {
                    fallback.profile_binding.as_ref().map(|b| b.id.as_str())
                }))
                .collect();
        let latest = answers
            .iter()
            .find(|(served, _, _)| *served == task)
            .filter(|(_, _, head)| head.as_deref() == Some(chain[0]))
            .and_then(|(_, profile, _)| profile.as_deref());
        facts.insert(
            format!("model_fallback:{task}"),
            json!({"chain":chain,"healthy":latest.map(|id| id == chain[0]),
                "state":latest.unwrap_or("unknown"),"durable":true}),
        );
    }
    // Drawing keeps its own compiled route; only an explicit chain has a spare to report.
    let images = images::current(store).await?;
    if images.head.is_some() && images.connections.len() > 1 {
        let chain: Vec<&str> = images.connections.iter().map(|c| c.id.as_str()).collect();
        let latest: Option<String> = sqlx::query_scalar::<_, Option<String>>(
            "SELECT t.profile_id FROM model_attempts t JOIN model_requests q ON q.id=t.logical
             WHERE q.route_task=? AND t.state='response' ORDER BY t.received_at DESC,t.rowid DESC LIMIT 1",
        )
        .bind(images::TASK)
        .fetch_optional(store.readers())
        .await?
        .flatten()
        .filter(|id| chain.contains(&id.as_str()));
        facts.insert(
            format!("model_fallback:{}", images::TASK),
            json!({"chain":chain,"healthy":latest.as_deref().map(|id| id == chain[0]),
                "state":latest.as_deref().unwrap_or("unknown"),"durable":true}),
        );
    }
    Ok(Value::Object(facts))
}

pub(crate) async fn invoke(store: &Store, request: Request) -> Result<Value> {
    let Some(service) = store.profile_files.as_ref() else {
        // Keep the credential boundary even when no file-backed model profile exists.
        if let Some((authority @ Authority::Bearer(_), capability)) = permission(&request) {
            let operators = store
                .control
                .as_ref()
                .and_then(|control| control.operator_path());
            let mut db = store.readers().begin().await?;
            config::authorize(&mut db, operators, authority, capability).await?;
        }
        return Err("configuration_unavailable".into());
    };
    crate::operator::domain::receipts::outcome(
        store
            .write(Mutation::ProfileConfig(service.clone(), Box::new(request)))
            .await?,
    )
}
