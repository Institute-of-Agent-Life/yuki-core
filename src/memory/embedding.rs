pub(crate) mod profile;
mod writer;
use crate::{
    Result,
    operator::config::Authority,
    store::{Mutation, Store},
};
use profile::Profile;
pub use profile::{Config, Mode};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::sync::{Arc, LazyLock};
use tokio::sync::Semaphore;

/// How much of a refused embedding response is read for its error and usage.
const REFUSAL_BYTES: usize = 64 * 1024;

/// MEMORY_EMBEDDING_HTTP_CONCURRENCY, for every embedding request of this process.
static REQUESTS: LazyLock<Option<Semaphore>> = LazyLock::new(|| {
    crate::settings::get()
        .embedding
        .http_concurrency
        .map(Semaphore::new)
});

fn client() -> Result<reqwest::Client> {
    Ok(reqwest::Client::builder()
        .connect_timeout(crate::model::chain::CONNECT_TIMEOUT)
        .timeout(crate::settings::get().embedding.request_timeout)
        .redirect(reqwest::redirect::Policy::none())
        .build()?)
}

pub struct Engine {
    pub(super) profile: Arc<Profile>,
    client: reqwest::Client,
    query_locks: [tokio::sync::Mutex<()>; 32],
}
impl Engine {
    /// The profile the stored vectors belong to.
    pub(crate) fn identity(&self) -> String {
        self.profile.identity()
    }
}
pub enum Outcome {
    Ok(String),
    /// A refusal with its whole body, read up to REFUSAL_BYTES.
    Rejected(i64, String),
    /// The request never reached the provider.
    NotSent,
    Unknown,
}
pub enum Change {
    Init,
    OpenReference(Arc<Profile>),
    Documents(Arc<Profile>),
    Query(Arc<Profile>, String, String, String, String),
    Dispatch(Arc<Profile>, String),
    Settle(Arc<Profile>, String, Outcome),
    Retry(String),
    /// Something a person asked to be done with the stored vectors, once for each request.
    Managed {
        profile: Arc<Profile>,
        authority: Authority,
        request: String,
        task: Task,
    },
}
pub(crate) enum Task {
    /// Ask again for what failed.
    Retry,
    /// Ask for every vector again, for exactly the memories its sender was shown.
    Rebuild(Set),
    /// Drop the vectors of every profile that nothing uses.
    Purge,
}
/// What a rebuild comes to: the memories it asks for again and those it leaves alone, by digest.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub(crate) struct Set {
    profile: String,
    again: String,
    left: String,
    /// Memories asked for again, requests at least, and memories left alone.
    pub cost: (i64, i64, i64),
}
pub async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::Init => writer::init(conn).await,
        Change::OpenReference(p) => Ok(json!(super::index::open(conn, p).await?)),
        Change::Documents(p) => writer::documents(conn, p).await,
        Change::Query(p, exec, actor, op, text) => {
            writer::query_job(conn, p, exec, actor, op, text).await
        }
        Change::Dispatch(p, id) => writer::dispatch(conn, p, id).await,
        Change::Settle(p, id, out) => writer::settle(conn, p, id, out).await,
        Change::Retry(profile) => writer::retry(conn, profile).await,
        Change::Managed {
            profile,
            authority,
            request,
            task,
        } => writer::managed(conn, profile, authority, request, task).await,
    }
}
/// End the requests an erasure fenced, in the erasure's own transaction.
pub(crate) async fn withdraw(conn: &mut SqliteConnection) -> Result<()> {
    writer::withdraw(conn).await
}
async fn write(store: &Store, change: Change) -> Result<Value> {
    store.write(Mutation::Vector(Box::new(change))).await
}
fn engine(store: &Store) -> Result<&Engine> {
    store
        .vectors
        .as_deref()
        .ok_or_else(|| "semantic embeddings disabled in lexical-only mode".into())
}
pub async fn status(store: &Store) -> Result<Value> {
    let Some(engine) = &store.vectors else {
        return Ok(json!({"mode":"lexical-only","embedding_enabled":false}));
    };
    let profile = engine.profile.identity();
    let (total,covered):(i64,i64)=sqlx::query_as("SELECT count(*),count(v.fact) FROM memory_facts f LEFT JOIN fact_vectors v ON v.fact=f.id AND v.revision=f.revision AND v.profile=? WHERE f.status='active'").bind(&profile).fetch_one(store.readers()).await?;
    let rows=sqlx::query("SELECT j.purpose,j.state,count(*) AS logical,sum((SELECT count(*) FROM model_attempts a WHERE a.logical=j.logical)) AS attempts,sum((SELECT count(*) FROM model_attempts a WHERE a.logical=j.logical AND a.ever_unknown)) AS unknowns,sum((SELECT coalesce(json_extract(a.usage_json,'$.input'),json_extract(a.usage_json,'$.input_tokens')) FROM model_attempts a WHERE a.logical=j.logical)) AS tokens FROM embedding_requests j WHERE j.profile=? GROUP BY j.purpose,j.state ORDER BY j.purpose,j.state").bind(&profile).fetch_all(store.readers()).await?;
    let usage:Vec<_>=rows.iter().map(|r|json!({"purpose":r.get::<&str,_>("purpose"),"state":r.get::<&str,_>("state"),"logical":r.get::<i64,_>("logical"),"attempts":r.get::<i64,_>("attempts"),"unknown":r.get::<i64,_>("unknowns"),"known_input_tokens":r.get::<Option<i64>,_>("tokens")})).collect();
    let degraded:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM embedding_items i JOIN embedding_requests j ON j.logical=i.logical WHERE j.profile=?1 AND i.state IN('missing','unknown')) OR coalesce((SELECT state IN('failed','partial','unknown') FROM embedding_requests WHERE profile=?1 AND purpose='query' ORDER BY rowid DESC LIMIT 1),0)").bind(&profile).fetch_one(store.readers()).await?;
    Ok(
        json!({"mode":"hybrid","profile":profile,"dimension":engine.profile.dimensions,"total":total,"covered":covered,"missing":total-covered,"degraded":degraded,"usage":usage}),
    )
}
pub async fn retry_missing(store: &Store) -> Result<Value> {
    write(store, Change::Retry(engine(store)?.profile.identity())).await
}
/// What asking for every vector again would come to now.
pub(crate) async fn rebuildable(store: &Store) -> Result<Set> {
    let profile = &engine(store)?.profile;
    writer::rebuildable(&mut *store.readers().acquire().await?, profile).await
}
pub(crate) async fn manage(
    store: &Store,
    authority: Authority,
    request: String,
    task: Task,
) -> Result<Value> {
    let change = Change::Managed {
        profile: engine(store)?.profile.clone(),
        authority,
        request,
        task,
    };
    write(store, change).await
}
/// One real request for one vector, outside the ledger of vectors as a model's trial is outside the
/// ledger of turns. What it finds is a category, never the provider's words.
pub(crate) async fn doctor(store: &Store) -> Result<Value> {
    let engine = engine(store)?;
    let p = &engine.profile;
    let failed = |category: &str| json!({"ok":false,"error_category":category});
    let key = match (&p.credential, &p.credential_hash, &p.key_env) {
        (Some(key), ..) => Some(key.as_str().to_owned()),
        (None, Some(_), _) => return Ok(failed("configuration")),
        (None, None, Some(name)) => match std::env::var(name) {
            Ok(key) => Some(key),
            Err(_) => return Ok(failed("configuration")),
        },
        (None, None, None) => None,
    };
    let _permit = match REQUESTS.as_ref() {
        Some(requests) => Some(requests.acquire().await?),
        None => None,
    };
    let text = "Fixed provider health check text.".to_owned();
    let mut request = engine
        .client
        .post(p.endpoint())
        .json(&p.wire(std::slice::from_ref(&text), true));
    if let Some(key) = key {
        request = request.bearer_auth(key);
    }
    use crate::model::profile_store::probe;
    let mut response = match request.send().await {
        Ok(response) => response,
        Err(error) => return Ok(failed(probe::transport_error(&error))),
    };
    let status = response.status().as_u16();
    let mut bytes = Vec::new();
    loop {
        match response.chunk().await {
            Ok(Some(chunk)) if chunk.len() <= 2 * 1024 * 1024 - bytes.len() => {
                bytes.extend_from_slice(&chunk);
            }
            Ok(Some(_)) => return Ok(failed("protocol")),
            Ok(None) => break,
            Err(error) => return Ok(failed(probe::transport_error(&error))),
        }
    }
    if let Some(category) = probe::status_error(status, &bytes, false) {
        return Ok(failed(category));
    }
    let answer: Value = serde_json::from_slice(&bytes).unwrap_or_default();
    Ok(match p.rows(&answer, 1).remove(0) {
        Some(vector) => json!({"ok":true,"dimensions":vector.len()}),
        None => failed("protocol"),
    })
}
pub async fn query(store: &Store, exec: &str, actor: &str, op: &str, text: &str) -> Result<Value> {
    let engine = engine(store)?;
    let p = &engine.profile;
    // Bound synchronization memory. Recheck current authority after joining an identical query.
    use sha2::{Digest, Sha256};
    let normalized = profile::bounded(text, p.max_characters, p.template_version);
    let stripe = usize::from(Sha256::digest(normalized.as_bytes())[0]) % engine.query_locks.len();
    let _flight = engine.query_locks[stripe].lock().await;
    let prepared = write(
        store,
        Change::Query(p.clone(), exec.into(), actor.into(), op.into(), text.into()),
    )
    .await?;
    if let Some(id) = prepared["logical"].as_str() {
        run(store, id).await
    } else {
        Ok(prepared)
    }
}
async fn run(store: &Store, id: &str) -> Result<Value> {
    let engine = engine(store)?;
    transport(store, &engine.profile, &engine.client, id).await
}
pub(crate) async fn run_scoped(store: &Store, profile: Arc<Profile>, id: &str) -> Result<Value> {
    transport(store, &profile, &client()?, id).await
}
async fn transport(
    store: &Store,
    p: &Arc<Profile>,
    client: &reqwest::Client,
    id: &str,
) -> Result<Value> {
    // A missing key and a wait come before the dispatch is recorded: a request given up here was never sent.
    let key = if let Some(key) = &p.credential {
        Some(key.as_str().to_owned())
    } else if p.credential_hash.is_some() {
        return Err("original_embedding_credentials_unavailable".into());
    } else {
        p.key_env.as_ref().map(std::env::var).transpose()?
    };
    let _permit = match REQUESTS.as_ref() {
        Some(requests) => Some(requests.acquire().await?),
        None => None,
    };
    let next = write(store, Change::Dispatch(p.clone(), id.into())).await?;
    if next["dispatch_now"] != true {
        return Err("embedding attempt already dispatched; no duplicate call".into());
    }
    let mut req = client
        .post(p.endpoint())
        .header("content-type", "application/json")
        .body(
            next["request_raw"]
                .as_str()
                .ok_or("missing original embedding request")?
                .to_owned(),
        );
    if let Some(key) = key {
        req = req.bearer_auth(key);
    }
    let outcome = match req.send().await {
        Ok(mut r) if r.status().is_success() => {
            let mut bytes = Vec::new();
            let mut valid = true;
            loop {
                match r.chunk().await {
                    Ok(Some(chunk)) if chunk.len() <= 32 * 1024 * 1024 - bytes.len() => {
                        bytes.extend_from_slice(&chunk)
                    }
                    Ok(None) => break,
                    _ => {
                        valid = false;
                        break;
                    }
                }
            }
            if valid {
                Outcome::Ok(String::from_utf8(bytes).unwrap_or_default())
            } else {
                Outcome::Unknown
            }
        }
        Ok(mut r) => {
            // A refusal keeps its structured error and usage for its class; one cut short or
            // past the bound stays unknown rather than being classed from its status alone.
            let status = i64::from(r.status().as_u16());
            let mut bytes = Vec::new();
            let complete = loop {
                match r.chunk().await {
                    Ok(Some(chunk)) if chunk.len() <= REFUSAL_BYTES - bytes.len() => {
                        bytes.extend_from_slice(&chunk)
                    }
                    Ok(None) => break true,
                    _ => break false,
                }
            };
            match String::from_utf8(bytes) {
                Ok(body) if complete => Outcome::Rejected(status, body),
                _ => Outcome::Unknown,
            }
        }
        Err(err) if err.is_connect() => Outcome::NotSent,
        Err(_) => Outcome::Unknown,
    };
    write(store, Change::Settle(p.clone(), id.into(), outcome)).await
}
pub async fn start(store: &mut Store, cfg: Config) -> Result<Option<tokio::task::JoinHandle<()>>> {
    let Some(profile) = cfg.embedding else {
        return Ok(None);
    };
    let profile = Arc::new(profile);
    let client = client()?;
    write(store, Change::Init).await?;
    store.vectors = Some(Arc::new(Engine {
        profile: profile.clone(),
        client,
        query_locks: std::array::from_fn(|_| tokio::sync::Mutex::new(())),
    }));
    let settings = &crate::settings::get().embedding;
    if !settings.worker {
        return Ok(None);
    }
    let store = store.clone();
    Ok(Some(tokio::spawn(async move {
        let mut tick = tokio::time::interval(settings.worker_interval);
        loop {
            tick.tick().await;
            // Ready batches drain without waiting for the next poll; the first one that does not
            // finish leaves the rest to it.
            loop {
                let step = async {
                    if writer::needs(&store, &profile).await? {
                        let job = write(&store, Change::Documents(profile.clone())).await?;
                        if let Some(id) = job["logical"].as_str() {
                            return Ok(run(&store, id).await?["state"] == "done");
                        }
                    }
                    Ok::<bool, Box<dyn std::error::Error + Send + Sync>>(false)
                }
                .await;
                match step {
                    Ok(true) => {}
                    Ok(false) => break,
                    Err(e) => {
                        eprintln!("Embedding worker: {e}");
                        break;
                    }
                }
            }
        }
    })))
}

/// Advance the optional comparison index by one committed page. A caller can
/// resume after a cold owner or short IPC deadline without claiming paid work.
pub(super) async fn open_reference(store: &Store) -> Result<bool> {
    let p = engine(store)?.profile.clone();
    let ready: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM retrieval_profiles WHERE profile=? AND cursor>=upper_bound)",
    )
    .bind(p.identity())
    .fetch_one(store.readers())
    .await?;
    Ok(ready || write(store, Change::OpenReference(p)).await? == true)
}

pub(crate) async fn prepare_scoped(
    conn: &mut SqliteConnection,
    profile: &Profile,
    fact: &str,
    revision: i64,
    parent: &str,
) -> Result<Value> {
    writer::selected_document(conn, profile, fact, revision, parent).await
}
