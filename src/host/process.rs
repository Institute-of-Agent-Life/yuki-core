use super::{
    Change, calls,
    grants::{self, Install},
    write,
};
use crate::{Result, store::Store};
use serde_json::{Value, json};
use std::{collections::HashMap, path::Path, process::Stdio, sync::Arc, time::Duration};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    process::Command,
    sync::{Mutex, mpsc, oneshot, watch},
};
use yuki_plugin_sdk::{Id, MAX_FRAME_BYTES, Peer, Received};

static NEXT_ID: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1);
struct Message {
    frame: Value,
    activity: Option<super::activity::Gate>,
    handle: Option<String>,
    flushed: Option<oneshot::Sender<()>>,
    fetch: Option<(Id, super::gateway_media::Gate)>,
    /// A delegation control, by its key, or its journal read: claimed at dequeue, which fills the
    /// frame's params.
    control: Option<(Id, String, bool)>,
}
struct Pending {
    handle: Option<String>,
    mentions_sha256: Option<String>,
    reply: oneshot::Sender<Result<Value>>,
}
/// Why a call has no answer although nobody can say anything was wrong with it. The words are for the log.
#[derive(Debug)]
pub(crate) enum Unanswered {
    /// There is no room for it here or in the plugin, which did nothing with it.
    Busy,
    /// It never left.
    Unsent,
    /// The session ended while it was open.
    Lost,
}
impl std::fmt::Display for Unanswered {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Self::Busy => "plugin busy",
            Self::Unsent => "plugin outbound queue unavailable",
            Self::Lost => "plugin session ended before the original reply",
        })
    }
}
impl std::error::Error for Unanswered {}
/// How long a received message waits for its gateway's forgetting, which is asked for every two seconds.
const INBOUND_PATIENCE: Duration = Duration::from_secs(8);

async fn owes(store: &Store, plugin: &str) -> bool {
    match store.readers().acquire().await {
        Ok(mut conn) => super::domain::owes(&mut conn, plugin)
            .await
            .unwrap_or(false),
        Err(_) => false,
    }
}

/// The code of a plugin's error that says it has no room and did nothing.
const BUSY: i64 = -32005;

#[derive(Clone)]
pub struct Session {
    pub generation: String,
    plugin: String,
    send: mpsc::Sender<Message>,
    stop: watch::Sender<bool>,
    closed: watch::Receiver<bool>,
    pending: Arc<Mutex<HashMap<Id, Pending>>>,
}
impl Session {
    pub fn stopped(&self) -> bool {
        *self.stop.borrow()
    }
    pub fn stop(&self) {
        self.stop.send_replace(true);
    }
    pub async fn wait_closed(&self) {
        let mut closed = self.closed.clone();
        if !*closed.borrow() {
            let _ = tokio::time::timeout(Duration::from_secs(5), closed.changed()).await;
        }
    }
    pub fn notify(&self, frame: Value) -> bool {
        self.send
            .try_send(Message {
                frame,
                activity: None,
                handle: None,
                fetch: None,
                flushed: None,
                control: None,
            })
            .is_ok()
    }
    pub(super) fn activity(&self, gate: super::activity::Gate) {
        let frame = json!({"jsonrpc":"2.0","method":"gateway.activity","params":{
            "lease_id":gate.execution,"route":gate.route,"enabled":gate.enabled,"ttl_ms":5000}});
        let _ = self.send.try_send(Message {
            frame,
            activity: Some(gate),
            handle: None,
            fetch: None,
            flushed: None,
            control: None,
        });
    }
    async fn reply(&self, frame: Value) -> Result<()> {
        let (tx, rx) = oneshot::channel();
        self.send
            .send(Message {
                frame,
                activity: None,
                handle: None,
                fetch: None,
                flushed: Some(tx),
                control: None,
            })
            .await?;
        tokio::time::timeout(Duration::from_secs(5), rx).await??;
        Ok(())
    }
    pub async fn call(
        &self,
        store: &Store,
        method: &str,
        params: Value,
        handle: Option<String>,
    ) -> Result<Value> {
        self.call_scoped(store, method, params, handle, None, None)
            .await
    }
    /// Write the delegation control `key` out as a tool.call, or with `read` its journal read. The
    /// writer claims it at dequeue; one it does not let out answers {"claimed": what the claim
    /// said} without reaching the plugin.
    pub async fn control(&self, store: &Store, key: &str, read: bool) -> Result<Value> {
        self.call_scoped(
            store,
            "tool.call",
            Value::Null,
            None,
            None,
            Some((key, read)),
        )
        .await
    }
    pub(super) async fn fetch_page(
        &self,
        store: &Store,
        params: Value,
        gate: super::gateway_media::Gate,
    ) -> Result<Value> {
        self.call_scoped(store, "gateway.media", params, None, Some(gate), None)
            .await
    }
    async fn call_scoped(
        &self,
        store: &Store,
        method: &str,
        params: Value,
        handle: Option<String>,
        fetch: Option<super::gateway_media::Gate>,
        control: Option<(&str, bool)>,
    ) -> Result<Value> {
        if grants::stable_base() && grants::methods()["methods"].get(method).is_none() {
            if let Some(handle) = handle {
                write(
                    store,
                    Change::Call(calls::Change::Unsent {
                        handle,
                        generation: self.generation.clone(),
                    }),
                )
                .await?;
            }
            return Err("method not supported by this base".into());
        }
        let patience = patience(method, &params);
        let id = Id::Text(format!(
            "host-{}",
            NEXT_ID.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
        ));
        let (tx, rx) = oneshot::channel();
        {
            let mut pending = self.pending.lock().await;
            if pending.len() >= 128 {
                drop(pending);
                if let Some(h) = handle {
                    write(
                        store,
                        Change::Call(calls::Change::Unsent {
                            handle: h,
                            generation: self.generation.clone(),
                        }),
                    )
                    .await?;
                }
                return Err(Unanswered::Busy.into());
            }
            pending.insert(
                id.clone(),
                Pending {
                    handle: handle.clone(),
                    mentions_sha256: params["arguments"]["mentions_source"]["sha256"]
                        .as_str()
                        .filter(|_| matches!(method, "gateway.plan_send" | "gateway.dispatch_part"))
                        .map(str::to_owned),
                    reply: tx,
                },
            );
        }
        let msg = Message {
            frame: json!({"jsonrpc":"2.0","id":id,"method":method,"params":params}),
            activity: None,
            handle: handle.clone(),
            fetch: fetch.map(|gate| (id.clone(), gate)),
            flushed: None,
            control: control.map(|(key, read)| (id.clone(), key.to_owned(), read)),
        };
        if self.send.try_send(msg).is_err() {
            self.pending.lock().await.remove(&id);
            if let Some(h) = handle {
                write(
                    store,
                    Change::Call(calls::Change::Unsent {
                        handle: h,
                        generation: self.generation.clone(),
                    }),
                )
                .await?;
            }
            return Err(Unanswered::Unsent.into());
        }
        let timeout = if let Some(handle) = &handle {
            sqlx::query_scalar::<_,f64>("SELECT json_extract(contract,'$.request_timeout_seconds') FROM code_parents WHERE handle=?").bind(handle).fetch_optional(store.readers()).await?.unwrap_or(patience)
        } else if method == "plugin.observe" {
            5.0
        } else {
            patience
        };
        match tokio::time::timeout(Duration::from_secs_f64(timeout), rx).await {
            Ok(Ok(reply)) => reply,
            Ok(Err(_)) => {
                self.stop();
                Err(Unanswered::Lost.into())
            }
            Err(_) => {
                self.stop();
                Err("plugin did not complete the original request".into())
            }
        }
    }
}

/// Seconds a call may take before its session counts as lost. A Manager method has its Manager's own
/// bounded wait inside it: waking the desktop, a read that waits for output, a copy of a large file.
fn patience(method: &str, params: &Value) -> f64 {
    use crate::tools::contract::{Method, STICKER_CATALOG};
    if method == "tool.call" && params["name"] == STICKER_CATALOG {
        // An index of a large collection is built inside one call.
        return 300.0;
    }
    // A gateway gives a file, a part or a recall up to fifty seconds, its wait for a turn and the platform together, and
    // says itself what came of it when that is over.
    if matches!(
        method,
        "gateway.media" | "gateway.dispatch_part" | "gateway.recall"
    ) {
        return 60.0;
    }
    let tool = params["name"]
        .as_str()
        .filter(|_| method == "tool.call")
        .and_then(Method::from_rpc);
    match tool {
        None => 12.0,
        Some(Method::Exec | Method::Control | Method::Environment) => 30.0,
        Some(Method::Read) => {
            let wait = params["arguments"]["wait_seconds"].as_f64().unwrap_or(0.0);
            30.0 + wait.clamp(0.0, 86_400.0)
        }
        Some(Method::Computer | Method::Browser | Method::Copy | Method::MediaRead) => 300.0,
    }
}

pub async fn launch(
    store: &Store,
    install: &Install,
    data: &Path,
    cleanup: bool,
) -> Result<(Session, oneshot::Receiver<bool>)> {
    let generation = write(
        store,
        Change::Start(
            install.id.clone(),
            cleanup,
            crate::memory::scope::hash(&serde_json::to_value(install)?),
        ),
    )
    .await?
    .as_str()
    .ok_or("missing generation")?
    .to_owned();
    let approved: String = sqlx::query_scalar(
        "SELECT grants FROM host_installations WHERE plugin=? AND generation=? AND enabled",
    )
    .bind(&install.id)
    .bind(&generation)
    .fetch_one(store.readers())
    .await?;
    let approved: std::collections::BTreeSet<String> = serde_json::from_str(&approved)?;
    let (send, mut queue) = mpsc::channel::<Message>(48);
    let (stop, mut stopping) = watch::channel(false);
    let (on_exit, closed) = watch::channel(false);
    let session = Session {
        generation: generation.clone(),
        plugin: install.id.clone(),
        send,
        stop,
        closed,
        pending: Default::default(),
    };
    let (ready, ready_rx) = oneshot::channel();
    let wd = data.join("plugins").join(&install.id);
    std::fs::create_dir_all(&wd)?;
    let mut command = Command::new(&install.program);
    command
        .args(if cleanup {
            install
                .erasure_args
                .as_ref()
                .ok_or("missing cleanup entry")?
        } else {
            &install.args
        })
        .current_dir(&wd)
        .env_clear()
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .kill_on_drop(true);
    for key in &install.env {
        let given = std::env::var_os(key)
            .or_else(|| crate::settings::get().directories.plugin_variable(key));
        if let Some(value) = given {
            command.env(key, value);
        }
    }
    #[cfg(windows)]
    if let Some(system) = std::env::var_os("SystemRoot") {
        command.env("SystemRoot", system);
    }
    command.env(
        "YUKI_PLUGIN_START_MODE",
        if cleanup { "erasure_only" } else { "normal" },
    );
    let mut binding = install.binding()?;
    binding.grants = approved.iter().cloned().collect();
    command.env("YUKI_PLUGIN_BINDING", serde_json::to_string(&binding)?);
    let mut child = command.spawn()?;
    let stdout = child.stdout.take().ok_or("plugin stdout missing")?;
    let mut stdin = child.stdin.take().ok_or("plugin stdin missing")?;
    let store_writer = store.clone();
    let id = install.id.clone();
    let instance = generation.clone();
    let halt = session.stop.clone();
    let mut w_stop = stopping.clone();
    let waiters = session.pending.clone();
    let writer = tokio::spawn(async move {
        loop {
            let mut msg = tokio::select! {biased;_=w_stop.changed()=>break,m=queue.recv()=>match m{Some(v)=>v,None=>break}};
            // A delegation control goes out only if the Host's dispatch check, run now in the
            // transaction that claims it, lets it; its frame is what that claim built.
            if let Some((request, key, read)) = &msg.control {
                let claimed = store_writer
                    .write(crate::store::Mutation::Delegation(
                        crate::work::delegation::Change::Claim {
                            key: key.clone(),
                            generation: Some(instance.clone()),
                            read: *read,
                        },
                    ))
                    .await
                    .unwrap_or(Value::Null);
                if let Some(params) = claimed.get("params") {
                    msg.frame["params"] = params.clone();
                } else {
                    if let Some(p) = waiters.lock().await.remove(request) {
                        let _ = p.reply.send(Ok(json!({ "claimed": claimed })));
                    }
                    continue;
                }
            }
            let Ok(mut bytes) = serde_json::to_vec(&msg.frame) else {
                break;
            };
            if bytes.len() > MAX_FRAME_BYTES {
                break;
            }
            // Check at dequeue, not at the earlier time the request entered the pipe queue.
            if let Some(gate) = &msg.activity {
                if gate.enabled
                    && !store_writer
                        .active_turns
                        .subscribe()
                        .borrow()
                        .contains_key(&gate.execution)
                {
                    continue;
                }
                if write(
                    &store_writer,
                    Change::ActivityDispatch(gate.clone(), id.clone(), instance.clone()),
                )
                .await
                .is_err()
                {
                    continue;
                }
            }
            if let Some((request, gate)) = &msg.fetch
                && let Err(error) = write(
                    &store_writer,
                    Change::FetchDispatch(Box::new(gate.clone()), id.clone(), instance.clone()),
                )
                .await
            {
                if let Some(p) = waiters.lock().await.remove(request) {
                    // One that may be asked again soon says so.
                    let denied = if error.is::<super::gateway_media::Away>() {
                        error
                    } else {
                        "original gateway media dispatch denied".into()
                    };
                    let _ = p.reply.send(Err(denied));
                }
                continue;
            }
            if let Some(h) = &msg.handle {
                match write(
                    &store_writer,
                    Change::Call(calls::Change::Dispatch {
                        plugin: id.clone(),
                        generation: instance.clone(),
                        handle: h.clone(),
                    }),
                )
                .await
                {
                    Ok(dispatched) if dispatched["refused"].is_string() => {
                        // Settled as refused without reaching the plugin; the next call goes on.
                        if let Ok(request) = serde_json::from_value::<Id>(msg.frame["id"].clone())
                            && let Some(p) = waiters.lock().await.remove(&request)
                        {
                            let _ = p
                                .reply
                                .send(Err(crate::ingress::group_recovery::Closed.into()));
                        }
                        continue;
                    }
                    Ok(_) => {}
                    Err(_) => {
                        let _ = write(
                            &store_writer,
                            Change::Call(calls::Change::Unsent {
                                handle: h.clone(),
                                generation: instance.clone(),
                            }),
                        )
                        .await;
                        break;
                    }
                }
            }
            bytes.push(b'\n');
            if stdin.write_all(&bytes).await.is_err() || stdin.flush().await.is_err() {
                break;
            }
            if let Some(tx) = msg.flushed {
                let _ = tx.send(());
            }
        }
        halt.send_replace(true);
    });
    let link = session.clone();
    let store = store.clone();
    tokio::spawn(async move {
        let mut peer = Peer::new(binding).expect("validated binding");
        let mut input = BufReader::new(stdout);
        let mut ready = Some(ready);
        let mut callbacks = tokio::task::JoinSet::new();
        loop {
            let mut bytes = Vec::new();
            let read = tokio::select! {biased;_=stopping.changed()=>break,
            r=async{(&mut input).take((MAX_FRAME_BYTES+1) as u64).read_until(b'\n',&mut bytes).await}=>r};
            if read.is_err() || bytes.last() != Some(&b'\n') || bytes.len() > MAX_FRAME_BYTES + 1 {
                break;
            }
            bytes.pop();
            let Ok(msg) = serde_json::from_slice::<Value>(&bytes) else {
                break;
            };
            if msg["jsonrpc"] != "2.0" {
                break;
            }
            if let Some(method) = msg["method"].as_str() {
                if method == "initialize" {
                    let Ok(Received::Reply(mut reply)) = peer.receive(&bytes) else {
                        break;
                    };
                    let accepted = reply.get("result").is_some();
                    if accepted {
                        let revisions = reply["result"]["method_revisions"].as_array_mut().unwrap();
                        for (name, d) in grants::methods()["methods"].as_object().unwrap() {
                            if approved.contains(d["grant"].as_str().unwrap())
                                && (!cleanup || d["grant"] == "forget.owner")
                            {
                                revisions.push(json!({"name":name,"revision":d["revision"]}));
                            }
                        }
                        reply["result"]["host_schema_revision"] = json!(2);
                    }
                    if accepted
                        && write(
                            &store,
                            Change::Online(link.plugin.clone(), link.generation.clone()),
                        )
                        .await
                        .is_err()
                    {
                        break;
                    }
                    if link.reply(reply).await.is_err() {
                        break;
                    }
                    if !accepted {
                        break;
                    }
                    if let Some(tx) = ready.take() {
                        let _ = tx.send(true);
                    }
                } else {
                    let valid_id = serde_json::from_value::<Id>(msg["id"].clone()).is_ok();
                    if !valid_id || msg.get("result").is_some() || msg.get("error").is_some() {
                        break;
                    }
                    if ready.is_some() || callbacks.len() >= 32 {
                        if !link.notify(json!({"jsonrpc":"2.0","id":msg["id"],"error":{"code":-32001,"message":"instance unavailable"}})){break;}
                        continue;
                    }
                    if grants::stable_base() && grants::methods()["methods"].get(method).is_none() {
                        if !link.notify(json!({"jsonrpc":"2.0","id":msg["id"],"error":{"code":-32601,"message":"method not supported by this base"}})) {
                            break;
                        }
                        continue;
                    }
                    let s = store.clone();
                    let l = link.clone();
                    let method = method.to_owned();
                    callbacks.spawn(async move{
                        let r=if matches!(method.as_str(),"llm.complete"|"llm.result") {
                            super::aux_model::callback(&s,&l.plugin,&l.generation,&method,msg["params"].clone()).await
                        } else if method=="vision.analyze" {
                            super::vision::plugins::callback(&s,&l.plugin,&l.generation,msg["params"].clone()).await
                        } else if method.starts_with("message.")||method.starts_with("onebot.") {
                            super::plugin_sends::callback(&s,&l.plugin,&l.generation,&method,msg["params"].clone()).await
                        } else if method.starts_with("notification.") {
                            super::notification::callback(&s,&l.plugin,&l.generation,&method,msg["params"].clone()).await
                        } else if method.starts_with("control.") {
                            super::control::callback(&s,&l.plugin,&l.generation,&method,msg["params"].clone()).await
                        } else if method.starts_with("session.") {
                            super::plugin_sessions::callback(&s,&l.plugin,&l.generation,&method,msg["params"].clone()).await
                        } else if method.starts_with("maintenance.") {
                            super::maintenance::callback(&s,&l.plugin,&l.generation,&method,msg["params"].clone()).await
                        } else if method.starts_with("participation.") {
                            super::participation::callback(&s,&l.plugin,&l.generation,&method,msg["params"].clone()).await
                        } else {
                            let digest = if method == "gateway.read_mentions" {
                                let handle = msg["params"]["handle"].as_str();
                                l.pending.lock().await.values()
                                    .find(|pending| handle.is_some() && pending.handle.as_deref() == handle)
                                    .and_then(|pending| pending.mentions_sha256.clone())
                            } else {
                                None
                            };
                            let since=std::time::Instant::now();
                            loop{
                                let said=write(&s,Change::Callback(l.plugin.clone(),l.generation.clone(),method.clone(),msg["params"].clone(),digest.clone())).await;
                                // A message that comes while its gateway owes a forgetting waits for that, which the
                                // gateway answers meanwhile: a refusal would end the gateway.
                                if said.is_ok()||method!="gateway.inbound"||since.elapsed()>=INBOUND_PATIENCE||!owes(&s,&l.plugin).await{break said;}
                                tokio::time::sleep(Duration::from_millis(50)).await;
                            }
                        };
                        let out=match r{
                            Ok(v)=>json!({"result":v}),
                            Err(e) if e.is::<super::maintenance::ReflectionDeferred>()=>
                                json!({"error":{"code":-32003,"message":"reflection_deferred_for_foreground"}}),
                            Err(_)=>json!({"error":{"code":-32003,"message":"method, grant or original scope denied"}})
                        };
                        let mut frame=out;frame["id"]=msg["id"].clone();frame["jsonrpc"]=json!("2.0");
                        if !l.notify(frame){l.stop();}
                    });
                }
            } else {
                let Ok(id) = serde_json::from_value::<Id>(msg["id"].clone()) else {
                    break;
                };
                let error = msg.get("error").is_some();
                if error == msg.get("result").is_some() {
                    break;
                }
                let Some(pending) = link.pending.lock().await.remove(&id) else {
                    break;
                };
                let result = if let Some(h) = pending.handle {
                    write(
                        &store,
                        Change::Call(calls::Change::Settle {
                            handle: h,
                            plugin: link.plugin.clone(),
                            generation: link.generation.clone(),
                            body: msg[if error { "error" } else { "result" }].clone(),
                            error,
                        }),
                    )
                    .await
                } else if error && msg["error"]["code"] == BUSY {
                    Err(Unanswered::Busy.into())
                } else if error {
                    Err("plugin rejected request".into())
                } else {
                    Ok(msg["result"].clone())
                };
                let _ = pending.reply.send(result);
            }
            while callbacks.try_join_next().is_some() {}
        }
        link.stop();
        writer.abort();
        let _ = writer.await;
        callbacks.abort_all();
        // Closing stdin lets a plugin end what it started itself, such as an upload in a process of its own, and a
        // rejected one consume the flushed reason. One that ignores EOF cannot hold up the owner indefinitely.
        if tokio::time::timeout(Duration::from_secs(1), child.wait())
            .await
            .is_err()
        {
            let _ = child.kill().await;
            let _ = child.wait().await;
        }
        let _ = write(
            &store,
            Change::Close(link.plugin.clone(), link.generation.clone()),
        )
        .await;
        link.pending.lock().await.clear();
        on_exit.send_replace(true);
    });
    Ok((session, ready_rx))
}
