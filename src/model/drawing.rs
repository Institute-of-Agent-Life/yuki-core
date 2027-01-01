//! Drawing as one durable run: recorded before it is paid for, never paid for twice.
//!
//! The run belongs to its draw call, and its paid request is an ordinary model request on a child
//! execution, so budget, usage and restart recovery are the ones every model call has. Whatever
//! ends the call that asked, the request goes on: a finished picture is billed and kept.
mod picture;
pub(crate) mod vendors;
mod wire;

use super::{
    attempt::{self, Action, BudgetExhausted, Hop},
    profile_store::images,
};
use crate::{
    Result,
    gateway::qq::Hub,
    media::{blob::Snapshot, drawings, handles},
    runtime::effects,
    store::{Mutation, Store},
    tools::{self, contract::Refusal, copy::Source},
};
use base64::{
    Engine,
    engine::general_purpose::{STANDARD_NO_PAD, URL_SAFE_NO_PAD},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::{collections::BTreeSet, sync::Arc, time::Duration};
pub(crate) use wire::Connection;
use wire::{Ask, Exchange, Failure, Picture, UNKNOWN};

/// How long the call itself waits before it hands back an id.
const FOREGROUND: Duration = Duration::from_secs(30);
const TASK: &str = "image_generation";

/// Usable connections in order. Only a chain the operator wrote may move on to the next.
#[derive(Default, Serialize, Deserialize)]
pub(crate) struct Route {
    /// The explicit route's own profile, kept even when it cannot draw.
    pub head: Option<String>,
    pub connections: Vec<Connection>,
}

/// One reference picture. A wrong choice of source is told apart per picture, once it is known
/// that anything can draw.
pub struct Reference {
    pub what: String,
    pub source: std::result::Result<Source, Refusal>,
}
pub struct Request {
    pub prompt: String,
    pub aspect: Option<String>,
    pub format: Option<String>,
    pub references: Vec<Reference>,
}

pub enum Change {
    /// Records the run and dispatches its first physical request in one transaction.
    Start {
        exec: String,
        actor: String,
        op: String,
        run: String,
        hop: Hop,
        request: String,
        sources: Vec<Source>,
    },
    Judged {
        attempt: String,
        status: u16,
        code: &'static str,
        not_drawn: bool,
        body: String,
        usage: String,
    },
    Finish {
        run: String,
        state: &'static str,
        result: Value,
        pictures: Vec<(String, Arc<Snapshot>)>,
    },
    /// One of the run's pictures is about to be, or now is, in the workspace under this name.
    Kept {
        run: String,
        name: String,
        digest: String,
    },
    /// That file is gone.
    Tidied { run: String, name: String },
    /// Settles a draw or read_command call from the run as it stands.
    Show {
        exec: String,
        actor: String,
        op: String,
        run: String,
    },
}

/// uuid5(NAMESPACE_URL, "yuki:draw:<execution>:<operation>"): one call names one run.
fn run_id(exec: &str, op: &str) -> String {
    url_uuid(&format!("yuki:draw:{exec}:{op}"))
}
/// uuid5(NAMESPACE_URL, name), as upstream names what one name must always find again.
pub(crate) fn url_uuid(name: &str) -> String {
    use sha1::{Digest, Sha1};
    const URL: [u8; 16] = [
        0x6b, 0xa7, 0xb8, 0x11, 0x9d, 0xad, 0x11, 0xd1, 0x80, 0xb4, 0x00, 0xc0, 0x4f, 0xd4, 0x30,
        0xc8,
    ];
    let mut hash = Sha1::new();
    hash.update(URL);
    hash.update(name);
    let mut id: [u8; 16] = hash.finalize()[..16].try_into().expect("sha1 is 20 bytes");
    id[6] = id[6] & 0x0f | 0x50;
    id[8] = id[8] & 0x3f | 0x80;
    let hex: String = id.iter().map(|byte| format!("{byte:02x}")).collect();
    format!(
        "{}-{}-{}-{}-{}",
        &hex[..8],
        &hex[8..12],
        &hex[12..16],
        &hex[16..20],
        &hex[20..]
    )
}
fn failed(failure: &Failure) -> (&'static str, Value) {
    let (state, status) = if failure.code == UNKNOWN {
        ("unknown", "unknown")
    } else {
        ("failed", "failed")
    };
    (
        state,
        json!({"kind":"draw","status":status,"error":failure.code,"message":failure.message}),
    )
}

/// What is told of a drawing whose request was forgotten.
fn forgotten() -> Value {
    json!({"kind":"draw","status":"failed","error":"source_unavailable","message":""})
}

async fn start(
    conn: &mut SqliteConnection,
    call: (&str, &str, &str),
    run: &str,
    hop: &Hop,
    request: &str,
    sources: &[Source],
) -> Result<Value> {
    let (exec, actor, op) = call;
    effects::authorize(conn, exec, actor, true).await?;
    if sqlx::query_scalar::<_, bool>("SELECT EXISTS(SELECT 1 FROM drawings WHERE id=?)")
        .bind(run)
        .fetch_one(&mut *conn)
        .await?
    {
        return Ok(json!({"dispatch_now":false}));
    }
    sqlx::query_scalar::<_, String>("SELECT operation_id FROM operations WHERE namespace=? AND operation_id=? AND target='draw' AND state='intent'")
        .bind(exec)
        .bind(op)
        .fetch_one(&mut *conn)
        .await?;
    drawings::depend(conn, exec, actor, sources).await?;
    let logical = format!("drawing:{run}");
    let entry: String = sqlx::query_scalar("SELECT coalesce(e.entry_id,o.conversation) FROM executions x LEFT JOIN events e ON e.id=x.source LEFT JOIN main_origins o ON o.ref=x.origin WHERE x.id=?")
        .bind(exec)
        .fetch_one(&mut *conn)
        .await?;
    super::search::activate_child(conn, exec, &entry, &logical, &hop.revision).await?;
    attempt::apply(
        conn,
        &Action::Reserve(attempt::Reservation {
            activation: logical.clone(),
            logical: logical.clone(),
            input: i64::try_from(request.len())?,
            output: 0,
            safe_rate_limit_once: false,
            native_tools: false,
            request: request.into(),
            kind: None,
            chain: None,
            task: Some(TASK.into()),
            continuation: None,
            ask: None,
        }),
    )
    .await?;
    sqlx::query(
        "INSERT INTO drawings(id,execution,operation,logical,state) VALUES(?,?,?,?,'running')",
    )
    .bind(run)
    .bind(exec)
    .bind(op)
    .bind(&logical)
    .execute(&mut *conn)
    .await?;
    attempt::apply(
        conn,
        &Action::Dispatch {
            attempt: format!("{logical}:0"),
            logical,
            next: Some(hop.clone()),
        },
    )
    .await
}

async fn finish(
    conn: &mut SqliteConnection,
    run: &str,
    state: &str,
    result: &Value,
    pictures: &[(String, Arc<Snapshot>)],
) -> Result<Value> {
    let row = sqlx::query("SELECT d.execution,d.logical,x.source FROM drawings d JOIN executions x ON x.id=d.execution WHERE d.id=? AND d.state='running'")
        .bind(run)
        .fetch_one(&mut *conn)
        .await?;
    let (exec, logical): (String, String) = (row.try_get("execution")?, row.try_get("logical")?);
    let erased =
        crate::privacy::source::product_erased(conn, &exec, row.try_get("source")?).await?;
    let (state, result) = if erased {
        ("failed", forgotten())
    } else {
        (state, result.clone())
    };
    if !erased {
        for (n, (name, data)) in pictures.iter().enumerate() {
            let n = i64::try_from(n + 1)?;
            // The call may have been cancelled since; what it paid for is kept all the same.
            let version =
                handles::keep_drawn(conn, &exec, &format!("draw:{run}:{n}"), name, data).await?;
            sqlx::query("INSERT INTO drawing_images(run,ordinal,version) VALUES(?,?,?)")
                .bind(run)
                .bind(n)
                .bind(version)
                .execute(&mut *conn)
                .await?;
        }
    }
    sqlx::query("UPDATE drawings SET state=?,result=?,finished=CURRENT_TIMESTAMP WHERE id=?")
        .bind(state)
        .bind(result.to_string())
        .bind(run)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE executions SET state=? WHERE origin=? AND state='running'")
        .bind(if state == "succeeded" {
            "completed"
        } else {
            "held"
        })
        .bind(logical)
        .execute(conn)
        .await?;
    Ok(json!({"erased":erased}))
}

/// `exec` was told what `producer` drew: it depends on the same messages, and on the memories `producer` was shown, so
/// that forgetting either takes what its requests and answers hold of the drawing.
async fn follow(conn: &mut SqliteConnection, exec: &str, producer: &str) -> Result<()> {
    for statement in [
        "INSERT OR IGNORE INTO main_dependencies SELECT ?1,e.id FROM events e WHERE e.id IN(SELECT source FROM executions WHERE id=?2 UNION SELECT event FROM main_dependencies WHERE execution=?2)",
        "INSERT OR IGNORE INTO memory_reads(fact,revision,execution) SELECT fact,revision,?1 FROM memory_reads WHERE execution=?2",
    ] {
        sqlx::query(statement)
            .bind(exec)
            .bind(producer)
            .execute(&mut *conn)
            .await?;
    }
    Ok(())
}

async fn show(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    op: &str,
    run: &str,
) -> Result<Value> {
    effects::authorize(conn, exec, actor, true).await?;
    let row = sqlx::query("SELECT d.execution,d.state,d.result,x.source FROM drawings d JOIN executions x ON x.id=d.execution WHERE d.id=?")
        .bind(run)
        .fetch_one(&mut *conn)
        .await?;
    let mut state: String = row.try_get("state")?;
    let producer: String = row.try_get("execution")?;
    let gone =
        crate::privacy::source::product_erased(conn, &producer, row.try_get("source")?).await?;
    let mut value: Value = match row.try_get::<Option<&str>, _>("result")? {
        _ if gone => {
            state = "failed".into();
            forgotten()
        }
        Some(result) => serde_json::from_str(result)?,
        None => json!({"kind":"draw","status":"running","message":"还在画"}),
    };
    value["id"] = json!(run);
    // Whatever it says of the drawing goes with what asked for it, an address of a picture that was lost included.
    if state != "running" && !gone {
        if producer != exec {
            follow(conn, exec, &producer).await?;
        }
        sqlx::query("INSERT OR IGNORE INTO drawing_views(execution,operation,run) VALUES(?,?,?)")
            .bind(exec)
            .bind(op)
            .bind(run)
            .execute(&mut *conn)
            .await?;
    }
    sqlx::query("UPDATE operations SET state=?,result=? WHERE namespace=? AND operation_id=? AND state='intent'")
        .bind(if matches!(state.as_str(), "running" | "succeeded") {
            "confirmed"
        } else {
            "failed"
        })
        .bind(value.to_string())
        .bind(exec)
        .bind(op)
        .execute(conn)
        .await?;
    Ok(Value::Null)
}

pub async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::Start {
            exec,
            actor,
            op,
            run,
            hop,
            request,
            sources,
        } => start(conn, (exec, actor, op), run, hop, request, sources).await,
        Change::Judged {
            attempt,
            status,
            code,
            not_drawn,
            body,
            usage,
        } => {
            attempt::judged(
                conn,
                attempt,
                i64::from(*status),
                code,
                *not_drawn,
                body,
                usage,
            )
            .await
        }
        Change::Finish {
            run,
            state,
            result,
            pictures,
        } => finish(conn, run, state, result, pictures).await,
        Change::Kept { run, name, digest } => {
            let (exec, source): (String, Option<i64>) = sqlx::query_as("SELECT d.execution,x.source FROM drawings d JOIN executions x ON x.id=d.execution WHERE d.id=?")
                .bind(run)
                .fetch_one(&mut *conn)
                .await?;
            let erased = crate::privacy::source::product_erased(conn, &exec, source).await?;
            sqlx::query(
                "INSERT OR IGNORE INTO drawing_files(run,name,digest,doomed) VALUES(?,?,?,?)",
            )
            .bind(run)
            .bind(name)
            .bind(digest)
            .bind(erased)
            .execute(&mut *conn)
            .await?;
            Ok(Value::Null)
        }
        Change::Tidied { run, name } => {
            sqlx::query("DELETE FROM drawing_files WHERE run=? AND name=?")
                .bind(run)
                .bind(name)
                .execute(conn)
                .await?;
            Ok(Value::Null)
        }
        Change::Show {
            exec,
            actor,
            op,
            run,
        } => show(conn, exec, actor, op, run).await,
    }
}
async fn write(store: &Store, change: Change) -> Result<Value> {
    store.write(Mutation::Drawing(Box::new(change))).await
}

/// Any picture as the JPEG every vision model takes, or a fixed code when it cannot be one.
pub(crate) fn readable_picture(
    data: &[u8],
    most: usize,
) -> std::result::Result<Vec<u8>, &'static str> {
    picture::prepare(data, most).map_err(|(code, _)| code)
}

/// A request that outlived its process has no result to wait for, and it is never sent again.
pub(crate) async fn recover(conn: &mut SqliteConnection) -> Result<()> {
    let (state, result) = failed(&Failure::new(UNKNOWN));
    sqlx::query("UPDATE executions SET state='held' WHERE state='running' AND origin IN(SELECT logical FROM drawings WHERE state='running')")
        .execute(&mut *conn)
        .await?;
    sqlx::query(
        "UPDATE drawings SET state=?,result=?,finished=CURRENT_TIMESTAMP WHERE state='running'",
    )
    .bind(state)
    .bind(result.to_string())
    .execute(conn)
    .await?;
    Ok(())
}

/// What the background needs of one run. Its connections are the ones that can take the call.
struct Job {
    run: String,
    routed: bool,
    connections: Vec<Connection>,
    ask: Ask,
}
impl Job {
    fn hop(&self, index: usize) -> Result<Hop> {
        let connection = &self.connections[index];
        let editing = !self.ask.references.is_empty();
        let later = index > 0;
        Ok(Hop {
            index: i64::try_from(index)?,
            profile_id: Some(connection.id.clone()),
            provider: Some(connection.provider.clone()),
            model: connection.requested_model(editing).into(),
            revision: connection.revision()?,
            request: later.then(|| connection.record(&self.ask).to_string()),
            output: later.then_some(0),
            resend: 0,
        })
    }
}

type Drawn = std::result::Result<(Vec<Picture>, usize), Failure>;

/// Sends the run's requests one after another. Only a refusal that proves nothing was drawn,
/// under a route the operator wrote, reaches the next connection; the durable dispatch checks
/// the same proof again.
async fn request(store: &Store, job: &Job) -> Result<Drawn> {
    let logical = format!("drawing:{}", job.run);
    let mut index = 0;
    loop {
        let connection = &job.connections[index];
        let attempt = format!("{logical}:{index}");
        let held = images::credentials(store, connection);
        let keyless = held.as_ref().is_some_and(|held| held.missing);
        let exchange = match held.filter(|held| !held.missing) {
            Some(credentials) => wire::send(connection, &credentials, &job.ask).await,
            None => Exchange::NotSent,
        };
        let (failure, not_accepted) = match exchange {
            Exchange::NotSent => {
                attempt::invoke(
                    store,
                    Action::NotSent {
                        attempt,
                        refusal: if keyless {
                            "credential_missing"
                        } else {
                            "connect_failed"
                        }
                        .into(),
                        diagnostic: None,
                    },
                )
                .await?;
                (Failure::new("provider_unreachable"), true)
            }
            Exchange::Unknown => {
                attempt::invoke(
                    store,
                    Action::Unknown {
                        attempt,
                        diagnostic: None,
                    },
                )
                .await?;
                return Ok(Err(Failure::new(UNKNOWN)));
            }
            Exchange::Answer(status, bytes) => {
                let reply = wire::read(connection, status, &bytes);
                match reply.outcome {
                    Ok(found) => {
                        attempt::invoke(
                            store,
                            Action::Response {
                                attempt,
                                body: reply.receipt,
                                usage: reply.usage,
                                intents: "[]".into(),
                            },
                        )
                        .await?;
                        return Ok(Ok(found));
                    }
                    Err(failure) if failure.code == UNKNOWN => {
                        attempt::invoke(
                            store,
                            Action::Hold {
                                attempt,
                                body: reply.receipt,
                                usage: reply.usage,
                                partial_bytes: None,
                                diagnostic: if wire::gave_up(status) {
                                    "gateway_timeout"
                                } else {
                                    "contradictory_answer"
                                }
                                .into(),
                                unknown: true,
                                status: i64::from(status),
                            },
                        )
                        .await?;
                        return Ok(Err(failure));
                    }
                    Err(failure) => {
                        let judged = write(
                            store,
                            Change::Judged {
                                attempt,
                                status,
                                code: failure.code,
                                not_drawn: failure.not_drawn(),
                                body: reply.receipt,
                                usage: reply.usage,
                            },
                        )
                        .await?;
                        (failure, judged["not_accepted"] == true)
                    }
                }
            }
        };
        index += 1;
        if !job.routed || !not_accepted || index == job.connections.len() {
            return Ok(Err(failure));
        }
        let next = attempt::invoke(
            store,
            Action::Dispatch {
                logical: logical.clone(),
                attempt: format!("{logical}:{index}"),
                next: Some(job.hop(index)?),
            },
        )
        .await;
        // No budget or no authority left for another request: the refusal already had stands.
        if !next.is_ok_and(|granted| granted["dispatch_now"] == true) {
            return Ok(Err(failure));
        }
    }
}

fn drawn_but(code: &'static str, problem: &str, address: Option<&str>) -> Failure {
    let mut message = format!("图已经画好并计费，但{problem}；不要直接重画，先告诉对方");
    if let Some(address) = address {
        message += &format!("。原图临时地址，可用 run_command 下载：{address}");
    }
    Failure { code, message }
}

/// The text with its percent escapes undone once.
fn unescaped(text: &str) -> String {
    let mut plain = Vec::with_capacity(text.len());
    let mut rest = text.as_bytes();
    while let Some((&first, after)) = rest.split_first() {
        let byte = (first == b'%')
            .then(|| after.get(..2))
            .flatten()
            .and_then(|pair| std::str::from_utf8(pair).ok())
            .and_then(|pair| u8::from_str_radix(pair, 16).ok());
        plain.push(byte.unwrap_or(first));
        rest = if byte.is_some() { &after[2..] } else { after };
    }
    String::from_utf8_lossy(&plain).into_owned()
}

/// Whether an address may be repeated: whole, since what signs it is what opens it, but not when it is no web
/// address, names a user, or carries a credential of this deployment, as it stands or encoded.
fn repeatable(address: &str, secrets: &[String]) -> bool {
    let Ok(url) = reqwest::Url::parse(address) else {
        return false;
    };
    if !matches!(url.scheme(), "http" | "https")
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return false;
    }
    !carries(address, secrets)
}

/// Whether an address holds a credential of this deployment, as it stands or encoded.
fn carries(address: &str, secrets: &[String]) -> bool {
    // An address inside another one is escaped twice.
    let once = unescaped(address);
    let twice = unescaped(&once);
    let forms = [address, &once, &twice].map(str::to_lowercase);
    let told = |secret: &str| {
        let secret = secret.to_lowercase();
        forms.iter().any(|form| {
            if secret.len() >= 6 {
                return form.contains(&secret);
            }
            // A short value stands in many words by chance: only a whole part of the address repeats it.
            form.split(|c: char| !c.is_alphanumeric() && !secret.contains(c))
                .any(|part| part == secret)
        })
    };
    secrets.iter().any(|secret| {
        told(secret)
            || [
                STANDARD_NO_PAD.encode(secret),
                URL_SAFE_NO_PAD.encode(secret),
            ]
            .iter()
            .any(|encoded| told(encoded))
    })
}

/// What this deployment tells the vendors the run may ask: their keys and every value of the headers it configures,
/// whatever a header is called, whole and in its parts ("Bearer <key>", "<name>=<cookie>; ...").
fn secrets(store: &Store, job: &Job) -> Vec<String> {
    let mut found = BTreeSet::new();
    for connection in &job.connections {
        let Some(held) = images::credentials(store, connection) else {
            continue;
        };
        found.extend(held.key.clone());
        for value in held.headers.values() {
            found.insert(value.trim().to_owned());
            for part in value.split([' ', ';', ',']) {
                let part = part.split_once('=').map_or(part, |(_, value)| value);
                found.insert(part.trim().to_owned());
            }
        }
    }
    // A scheme's name is no secret, and every other word is.
    found.retain(|secret| {
        !matches!(
            secret.to_lowercase().as_str(),
            "" | "bearer" | "basic" | "token"
        )
    });
    found.into_iter().collect()
}

async fn keep(
    store: &Store,
    job: &Job,
    number: usize,
    drawn: Picture,
) -> std::result::Result<(Value, (String, Arc<Snapshot>)), Failure> {
    let run = job.run.as_str();
    let (data, address) = match drawn {
        Picture::Bytes(data) => (data, None),
        Picture::Url(address) => {
            let secrets = secrets(store, job);
            let told = repeatable(&address, &secrets).then(|| address.clone());
            // A key is not sent to whoever an answer names, the vendor itself included.
            let data = drawings::fetch(store, &address, |next| !carries(next, &secrets)).await;
            match data {
                Ok(data) => (data, told),
                Err(_) => {
                    let problem = "没能下载下来";
                    return Err(drawn_but("image_download_failed", problem, told.as_deref()));
                }
            }
        }
    };
    let read = tokio::task::spawn_blocking(move || (picture::facts(&data), data)).await;
    let Ok((Some((format, width, height)), data)) = read else {
        return Err(Failure::new("invalid_image"));
    };
    let lost = || drawn_but("image_not_stored", "没能存进工作区", address.as_deref());
    let suffix = if format == "jpeg" { "jpg" } else { format };
    let full = format!("{run}-{number}.{suffix}");
    let data = Arc::new(Snapshot::new(data).map_err(|_| lost())?);
    let (name, path) = drawings::keep(store, run, full, data.clone())
        .await
        .map_err(|_| lost())?;
    Ok((
        json!({"path":path,"format":format,"width":width,"height":height}),
        (name, data),
    ))
}

async fn draw(store: &Store, job: &Job) -> Result<()> {
    let (state, result, pictures) = match request(store, job).await? {
        Err(failure) => {
            let (state, result) = failed(&failure);
            (state, result, vec![])
        }
        Ok((drawn, missing)) => {
            let (mut images, mut pictures, mut lost) = (vec![], vec![], vec![]);
            for (n, picture) in drawn.into_iter().enumerate() {
                match keep(store, job, n + 1, picture).await {
                    Ok((image, kept)) => {
                        images.push(image);
                        pictures.push(kept);
                    }
                    Err(failure) => lost.push(failure),
                }
            }
            match lost.first() {
                Some(failure) if images.is_empty() => {
                    let (state, result) = failed(failure);
                    (state, result, pictures)
                }
                _ => {
                    let mut result = json!({"kind":"draw","status":"succeeded","images":images});
                    let absent = lost.len() + missing;
                    if absent > 0 {
                        let why = lost
                            .first()
                            .map(|failure| format!("：{}", failure.message))
                            .unwrap_or_default();
                        result["message"] =
                            json!(format!("另有 {absent} 张没有画出来或没有存下{why}"));
                    }
                    ("succeeded", result, pictures)
                }
            }
        }
    };
    write(
        store,
        Change::Finish {
            run: job.run.clone(),
            state,
            result,
            pictures,
        },
    )
    .await?;
    Ok(())
}

/// Nothing awaits the run, so whatever stops it still gives it an ending: whether it was drawn
/// is unknown.
fn spawn(store: Store, job: Job) {
    tokio::spawn(async move {
        let run = job.run.clone();
        let owned = store.clone();
        let work = tokio::spawn(async move { draw(&owned, &job).await });
        if !matches!(work.await, Ok(Ok(()))) {
            eprintln!("Drawing {run} ended without a recorded outcome");
            let (state, result) = failed(&Failure::new(UNKNOWN));
            // A closed store leaves it to the next start, which records the same ending.
            let _ = write(
                &store,
                Change::Finish {
                    run,
                    state,
                    result,
                    pictures: vec![],
                },
            )
            .await;
        }
    });
}

/// Checks everything that can fail for free, records the request, then pays once.
async fn begin(
    store: &Store,
    hub: &Hub,
    call: (&str, &str, &str),
    run: &str,
    request: &Request,
) -> Result<()> {
    let (exec, actor, op) = call;
    let route = images::current(store).await?;
    if route.connections.is_empty() {
        return Err(Refusal::new(
            "no_image_model",
            if route.head.is_some() {
                "image_generation 指定的模型不能用来画图；需要部署者换成带 API key 的画图模型"
            } else {
                "还没有能画图的 key，画不了图。请部署者加一个支持画图的供应商的 key，例如 OpenAI、Gemini、通义千问、智谱、火山方舟、MiniMax、OpenRouter、硅基流动或 xAI；ChatGPT 套餐登录不能画图"
            },
        )
        .into());
    }
    let wanted = request.references.len();
    let connections: Vec<Connection> = route
        .connections
        .into_iter()
        .filter(|connection| connection.defaults().max_references >= wanted)
        .collect();
    if connections.is_empty() {
        return Err(Refusal::new(
            "too_many_references",
            format!("现在能用的画图模型收不了 {wanted} 张参考图；减少参考图，或只用文字画"),
        )
        .into());
    }
    let (mut references, mut sources) = (Vec::with_capacity(wanted), Vec::with_capacity(wanted));
    for (n, reference) in request.references.iter().enumerate() {
        let unusable = |code: &str, reason: &str| {
            Refusal::new(
                code,
                format!("第{}张参考图用不了，没有画图，也没有付费：{reason}", n + 1),
            )
        };
        let source = reference
            .source
            .as_ref()
            .map_err(|refusal| unusable(&refusal.error, &refusal.message))?;
        let data = drawings::reference(store, hub, exec, actor, source)
            .await
            .map_err(|error| match error.downcast_ref::<Refusal>() {
                Some(refusal) => unusable(&refusal.error, &refusal.message),
                None => unusable("reference_unavailable", "暂时读不到"),
            })?;
        let prepared =
            tokio::task::spawn_blocking(move || picture::prepare(&data, picture::MAX_PREPARED))
                .await?;
        references.push(prepared.map_err(|(code, reason)| unusable(code, reason))?);
        sources.push(source.clone());
    }
    if !crate::host::personal::devices_api::environment_reachable().await {
        return Err(Refusal::new(
            "sandbox_unavailable",
            "你的环境现在连不上，画好的图没处放，没有画图，也没有付费",
        )
        .into());
    }
    if !drawings::writable(store).await.unwrap_or(false) {
        return Err(Refusal::new(
            "workspace_unavailable",
            "工作区现在不能写入文件，没有画图，也没有付费",
        )
        .into());
    }
    let mut prompt = request.prompt.clone();
    if wanted > 0 {
        let names: Vec<String> = request
            .references
            .iter()
            .enumerate()
            .map(|(n, reference)| format!("第{}张：{}", n + 1, reference.what))
            .collect();
        prompt = format!("参考图按顺序：\n{}\n\n{prompt}", names.join("\n"));
    }
    let job = Job {
        run: run.into(),
        routed: route.head.is_some(),
        connections,
        ask: Ask {
            prompt,
            aspect: request.aspect.clone(),
            format: request.format.clone(),
            references,
        },
    };
    let started = write(
        store,
        Change::Start {
            exec: exec.into(),
            actor: actor.into(),
            op: op.into(),
            run: run.into(),
            hop: job.hop(0)?,
            request: job.connections[0].record(&job.ask).to_string(),
            sources,
        },
    )
    .await
    .map_err(|error| -> Box<dyn std::error::Error + Send + Sync> {
        if error.is::<BudgetExhausted>() {
            Refusal::new(
                "budget_exhausted",
                "这一轮的模型请求额度已经用完，没有画图，也没有付费",
            )
            .into()
        } else {
            error
        }
    })?;
    if started["dispatch_now"] == true {
        spawn(store.clone(), job);
    }
    Ok(())
}

/// One draw call. A repeated call reads the one run it already has.
pub(crate) async fn perform(
    store: &Store,
    hub: &Hub,
    exec: &str,
    actor: &str,
    op: &str,
    request: &Request,
) -> Result<()> {
    let run = run_id(exec, op);
    let known: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM drawings WHERE id=?)")
        .bind(&run)
        .fetch_one(store.readers())
        .await?;
    if !known && let Err(error) = begin(store, hub, (exec, actor, op), &run, request).await {
        return match error.downcast::<Refusal>() {
            Ok(refusal) => tools::refuse(store, exec, actor, op, &refusal).await,
            Err(error) => Err(error),
        };
    }
    read(store, (exec, actor, op), &run, FOREGROUND).await
}

/// Settles a call with the run's ending, or with its id when `wait` passes first.
pub(crate) async fn read(
    store: &Store,
    call: (&str, &str, &str),
    run: &str,
    wait: Duration,
) -> Result<()> {
    let (exec, actor, op) = call;
    let until = tokio::time::Instant::now() + wait;
    loop {
        let (running, cancelled): (bool, bool) = sqlx::query_as("SELECT d.state='running',x.cancelled FROM drawings d JOIN executions x ON x.id=?2 WHERE d.id=?1")
            .bind(run)
            .bind(exec)
            .fetch_one(store.readers())
            .await?;
        if !running || cancelled || tokio::time::Instant::now() >= until {
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    write(
        store,
        Change::Show {
            exec: exec.into(),
            actor: actor.into(),
            op: op.into(),
            run: run.into(),
        },
    )
    .await?;
    Ok(())
}

/// Whether this execution may read a drawing: it drew it, shares its Work, or serves the same
/// person in the same conversation.
pub(crate) async fn readable(store: &Store, exec: &str, actor: &str, run: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM drawings d JOIN executions x ON x.id=d.execution JOIN executions me ON me.id=?2
           LEFT JOIN events xe ON xe.id=x.source LEFT JOIN main_origins xo ON xo.ref=x.origin
           LEFT JOIN events me_e ON me_e.id=me.source LEFT JOIN main_origins me_o ON me_o.ref=me.origin
         WHERE d.id=?1 AND (x.id=me.id OR x.work_id=me.work_id
           OR (coalesce(x.original_actor,x.origin)=?3 AND coalesce(xe.entry_id,xo.conversation)=coalesce(me_e.entry_id,me_o.conversation))))",
    )
    .bind(run)
    .bind(exec)
    .bind(actor)
    .fetch_one(store.readers())
    .await?)
}

/// Whether a run was drawn for this Work, so the Work may wait for it.
pub(crate) async fn of_work(conn: &mut SqliteConnection, work: &str, run: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM drawings d JOIN executions x ON x.id=d.execution WHERE d.id=?1
           AND (x.work_id=?2 OR EXISTS(SELECT 1 FROM work_runs r WHERE r.execution=x.id AND r.work=?2)))",
    )
    .bind(run)
    .bind(work)
    .fetch_one(conn)
    .await?)
}

/// A drawing cannot be stopped once it is sent.
pub(crate) fn uncontrollable() -> Refusal {
    Refusal::new(
        "drawing_cannot_be_controlled",
        "画图请求发出后不能撤回或操作，会照常计费；不想要的图不发就行",
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn one_call_names_one_run() {
        assert_eq!(run_id("e", "o"), run_id("e", "o"));
        assert_ne!(run_id("e", "o"), run_id("e", "p"));
        // python: uuid.uuid5(uuid.NAMESPACE_URL, "yuki:draw:e:o")
        assert_eq!(run_id("e", "o"), "6ccf1ac1-af55-5c6a-bcfd-02241e876715");
    }

    #[tokio::test]
    async fn every_way_of_forgetting_reaches_the_drawing_and_who_was_told_of_it() {
        use sqlx::Connection;
        for (table, forget) in [
            ("source", "INSERT INTO invalidated_sources VALUES(1,'p',1)"),
            (
                "mention",
                "INSERT INTO participation_mention_redactions VALUES('a',1)",
            ),
            (
                "session",
                "INSERT INTO plugin_session_redactions VALUES('a','r')",
            ),
            (
                "memory",
                "INSERT INTO memory_read_redactions(execution) VALUES('a')",
            ),
        ] {
            let data =
                std::env::temp_dir().join(format!("yuki-drawn-{table}-{}", std::process::id()));
            let _ = std::fs::remove_dir_all(&data);
            std::fs::create_dir_all(&data).unwrap();
            crate::store::bootstrap(&data).await.unwrap();
            let options = sqlx::sqlite::SqliteConnectOptions::new()
                .filename(data.join("core.sqlite"))
                .foreign_keys(false);
            let mut conn = SqliteConnection::connect_with(&options).await.unwrap();
            sqlx::raw_sql(
                "INSERT INTO executions(id,source,original_actor,state) VALUES('a',1,'p','completed'),('b',2,'p','completed');
                 INSERT INTO operations(namespace,operation_id,action,target,payload,state,result) VALUES
                  ('a','draw','external','t','{}','failed','{}'),('b','draw','external','t','{}','failed','{}'),
                  ('b','read','external','t','{}','confirmed','{\"url\":1}');
                 INSERT INTO drawings(id,execution,operation,logical,state,result) VALUES
                  ('ra','a','draw','la','failed','{\"url\":1}'),('rb','b','draw','lb','failed','{\"url\":1}');
                 INSERT INTO drawing_files(run,name,digest) VALUES('ra','n','d'),('rb','m','d');
                 INSERT INTO drawing_views VALUES('b','read','ra');",
            )
            .execute(&mut conn)
            .await
            .unwrap();
            sqlx::raw_sql(forget).execute(&mut conn).await.unwrap();
            let left: Vec<(String, bool, bool)> = sqlx::query_as(
                "SELECT d.id,d.result LIKE '%url%',f.doomed FROM drawings d JOIN drawing_files f ON f.run=d.id ORDER BY d.id",
            )
            .fetch_all(&mut conn)
            .await
            .unwrap();
            assert_eq!(
                left,
                [("ra".into(), false, true), ("rb".into(), true, false)],
                "{table}"
            );
            let told: String =
                sqlx::query_scalar("SELECT result FROM operations WHERE operation_id='read'")
                    .fetch_one(&mut conn)
                    .await
                    .unwrap();
            assert_eq!(told, r#"{"erased":true}"#, "{table}");
        }
    }

    #[tokio::test]
    async fn who_was_told_of_a_drawing_depends_on_the_messages_and_memories_behind_it() {
        use sqlx::Connection;
        let data = std::env::temp_dir().join(format!("yuki-drawn-followed-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&data);
        std::fs::create_dir_all(&data).unwrap();
        crate::store::bootstrap(&data).await.unwrap();
        let options = sqlx::sqlite::SqliteConnectOptions::new()
            .filename(data.join("core.sqlite"))
            .foreign_keys(false);
        let mut conn = SqliteConnection::connect_with(&options).await.unwrap();
        sqlx::raw_sql(
            "INSERT INTO events(id,source_scope,source_key,account_id,bot_stage,observed_at,envelope,mentions)
              VALUES(1,'s','1','a','b',0,'{}','[]'),(2,'s','2','a','b',0,'{}','[]');
             INSERT INTO executions(id,source,original_actor,state) VALUES('a',1,'p','completed'),('b',3,'p','completed');
             INSERT INTO main_dependencies VALUES('a',2);
             INSERT INTO memory_reads VALUES('fact',4,'a');",
        )
        .execute(&mut conn)
        .await
        .unwrap();
        follow(&mut conn, "b", "a").await.unwrap();
        let behind: (String, String) = sqlx::query_as(
            "SELECT (SELECT group_concat(event) FROM (SELECT event FROM main_dependencies WHERE execution='b' ORDER BY event)),
              (SELECT group_concat(fact||revision) FROM memory_reads WHERE execution='b')",
        )
        .fetch_one(&mut conn)
        .await
        .unwrap();
        assert_eq!(behind, ("1,2".into(), "fact4".into()));
    }

    #[test]
    fn an_address_is_repeated_unless_it_carries_what_the_deployment_sends() {
        let secrets = ["key-0123".to_owned(), "a/b+c=dd".into(), "eu1".into()];
        let told = |address: &str| repeatable(address, &secrets);
        assert!(told(
            "https://cdn.test/eu12/a.png?X-Amz-Signature=0f%2F&token=vendor"
        ));
        for address in [
            "https://cdn.test/a.png?k=key-0123",
            "https://cdn.test/a.png?k=KEY%2D0123",
            "https://cdn.test/a.png?next=https%3A%2F%2Fb.test%3Fk%3Dkey%252D0123",
            "https://cdn.test/a.png?k=a%2Fb%2Bc%3Ddd",
            "https://cdn.test/a.png?k=a2V5LTAxMjM",
            "https://cdn.test/eu1/a.png",
            "https://me:word@cdn.test/a.png",
            "file:///etc/a.png",
        ] {
            assert!(!told(address), "{address}");
        }
    }

    #[test]
    fn an_unknown_outcome_is_not_a_failure() {
        let (state, result) = failed(&Failure::new(UNKNOWN));
        assert_eq!((state, &result["status"]), ("unknown", &json!("unknown")));
        assert!(result["message"].as_str().unwrap().contains("不会重画"));
        assert_eq!(failed(&Failure::new("no_image")).0, "failed");
    }
}
