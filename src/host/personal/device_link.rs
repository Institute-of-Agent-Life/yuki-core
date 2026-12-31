//! A Manager call that names a computer connected to this Host runs there, over the Connector's own
//! wire. The call is still the installed plugin's: opened, dispatched and settled as one of its host
//! calls, so ownership, revocation and the original receipt are checked where they are for any other.
use super::{
    credentials::{self, Purpose},
    devices_api,
};
use crate::{
    Result,
    host::{Change, calls, write},
    media::blob::{MAX_BYTES, Snapshot},
    store::Store,
    tools::contract::Method,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::time::Duration;
use tokio::{sync::oneshot, time::timeout};

/// Seconds the first result of a command waits for output or the exit (upstream FIRST_RESULT_SECONDS).
const FIRST_RESULT: f64 = 4.5;
/// Raw bytes in one part of a file sent to a computer.
const PART: usize = 65536;
const OFFLINE: &str = "这台电脑不在线，本次没有执行";

/// A computer whose Connector is connected to this Host now, under a credential still in force.
pub(crate) async fn linked(db: &mut SqliteConnection, device: &str) -> Result<bool> {
    let connection: Option<String> =
        sqlx::query_scalar("SELECT connection FROM agent_links WHERE device=?")
            .bind(device)
            .fetch_optional(&mut *db)
            .await?;
    Ok(connection.is_some_and(|c| devices_api::online(&c))
        && credentials::device(db, device, Purpose::Connector)
            .await
            .is_ok())
}

/// The computer a command was started on, from its record, or for an older one from the receipt of the call
/// that started it.
pub(crate) async fn run_device(db: &mut SqliteConnection, run: &str) -> Result<Option<String>> {
    if let Some(device) = crate::host::terminal_work::device(db, run).await? {
        return Ok(Some(device));
    }
    Ok(
        sqlx::query_scalar("SELECT device FROM agent_runs WHERE run=? LIMIT 1")
            .bind(run)
            .fetch_optional(db)
            .await?,
    )
}

/// Whether this call goes to a computer connected here, not to the plugin's process.
pub(crate) async fn reaches(store: &Store, request: &calls::Request, handle: &str) -> Result<bool> {
    if request.method != "tool.call" || Method::from_rpc(&request.name).is_none() {
        return Ok(false);
    }
    let mut db = store.readers().acquire().await?;
    // A command goes the way its record says, whatever has connected or left since.
    if let Some(host) = crate::host::terminal_work::carried_by_host(&mut db, handle).await? {
        return Ok(host);
    }
    for key in ["device_id", "to_device"] {
        if let Some(device) = request.args[key].as_str()
            && linked(&mut db, device).await?
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Dispatch, run and settle one call. A refusal at dispatch leaves it unsent.
pub(crate) async fn run(
    store: &Store,
    request: &calls::Request,
    generation: &str,
    handle: &str,
) -> Result<Value> {
    let call = Call {
        store,
        request,
        generation,
        handle,
    };
    carry(store, request, generation, handle, call.perform()).await
}
/// Dispatch a plugin's call, let the Host itself perform it, and settle it with what came of that.
pub(crate) async fn carry(
    store: &Store,
    request: &calls::Request,
    generation: &str,
    handle: &str,
    perform: impl Future<Output = Result<Outcome>>,
) -> Result<Value> {
    let _carrying = crate::host::terminal_work::Carrying::begin(handle);
    let dispatched = write(
        store,
        Change::Call(calls::Change::Dispatch {
            plugin: request.plugin.clone(),
            generation: generation.into(),
            handle: handle.into(),
        }),
    )
    .await;
    if let Err(error) = dispatched {
        write(
            store,
            Change::Call(calls::Change::Unsent {
                handle: handle.into(),
                generation: generation.into(),
            }),
        )
        .await?;
        return Err(error);
    }
    let (body, error) = match perform.await {
        Ok(Outcome::Done(data)) => (json!({"ok":true,"data":data}), false),
        Ok(Outcome::Refused(code, message)) => {
            let mut data = json!({"message":message});
            if request.name == Method::Exec.rpc() {
                // The record of the command is closed by this word, not by what the code means.
                data["admitted"] = json!(false);
            }
            (json!({"ok":false,"error":code,"data":data}), false)
        }
        Ok(Outcome::Failed(code, data)) => (json!({"ok":false,"error":code,"data":data}), false),
        // Whatever broke after dispatch, the other side may have acted.
        Ok(Outcome::Unknown) | Err(_) => {
            (json!({"code":-32010,"message":"the answer was lost"}), true)
        }
    };
    write(
        store,
        Change::Call(calls::Change::Settle {
            handle: handle.into(),
            plugin: request.plugin.clone(),
            generation: generation.into(),
            body,
            error,
        }),
    )
    .await
}

pub(crate) enum Outcome {
    Done(Value),
    /// Refused before anything ran.
    Refused(String, String),
    /// It ran, and ended or goes on with this error: the answer still names its run.
    Failed(String, Value),
    Unknown,
}
pub(crate) fn refused(code: &str, message: &str) -> Outcome {
    Outcome::Refused(code.into(), message.into())
}

pub(crate) enum Answer {
    Said(Value),
    /// The command never left this Host.
    Unsent,
    /// It left, and no answer came back.
    Lost,
}

/// A Connector refuses with a code, or with an object that carries one.
fn error_of(value: &Value) -> Option<(String, String)> {
    let error = value.get("error").filter(|e| !e.is_null())?;
    let code = error["code"].as_str().or(error.as_str());
    let message = error["message"].as_str().or(value["message"].as_str());
    Some((
        code.unwrap_or("device_refused").into(),
        message.unwrap_or("这台电脑没有执行").into(),
    ))
}

/// The Connector features a screen call relies on (upstream computer_features). An older Connector
/// would silently ignore the arguments it does not know, so the call is refused before it is sent.
fn features(args: &Value) -> Vec<&str> {
    let action = args["action"].as_str().unwrap_or_default();
    let given = |key: &str| args.get(key).is_some_and(|v| !v.is_null());
    let mut needed = vec![];
    if given("scale") {
        needed.push("scale");
    }
    if action == "zoom" {
        needed.push("zoom");
    }
    if action == "elements" || given("element") {
        needed.push("elements");
    }
    let pointed = matches!(
        action,
        "click"
            | "double_click"
            | "triple_click"
            | "right_click"
            | "middle_click"
            | "drag"
            | "scroll"
    );
    if pointed && given("text") {
        needed.push("modifiers");
    }
    if matches!(action, "triple_click" | "middle_click") {
        needed.push(action);
    }
    if given("repeat") {
        needed.push("key_repeat");
    }
    needed
}

/// One command to the computer's Connector, whose journal answers a repeated `id` with the original
/// receipt.
pub(crate) async fn ask(
    store: &Store,
    device: &str,
    id: String,
    mut command: Value,
    seconds: f64,
) -> Result<Answer> {
    let connection: Option<String> =
        sqlx::query_scalar("SELECT connection FROM agent_links WHERE device=?")
            .bind(device)
            .fetch_optional(store.readers())
            .await?;
    let Some(sender) = connection.as_deref().and_then(devices_api::sender) else {
        return Ok(Answer::Unsent);
    };
    command["type"] = json!("command");
    command["id"] = json!(id);
    let (tx, rx) = oneshot::channel();
    if sender.try_send((command, tx)).is_err() {
        return Ok(Answer::Unsent);
    }
    Ok(
        match timeout(Duration::from_secs_f64(seconds.min(86_400.0)), rx).await {
            Ok(Ok(value)) => Answer::Said(value),
            _ => Answer::Lost,
        },
    )
}

/// One whole file of the computer, checked against the size and hash it was opened with.
/// `handle` names the call, and so each command it takes.
pub(crate) async fn fetch(
    store: &Store,
    handle: &str,
    device: &str,
    path: &str,
) -> Result<std::result::Result<Snapshot, (String, String)>> {
    let said = |code: &str, message: &str| (code.to_owned(), message.to_owned());
    let unavailable = || {
        said(
            "device_file_read_unavailable",
            "本人电脑当前离线或没有回应，本次没有读取文件",
        )
    };
    let key = format!("{}:{}", handle, crate::memory::scope::hash(&json!(path)));
    let open = json!({"resource":"file","action":"stat","arguments":{"path":path}});
    let Answer::Said(meta) = ask(store, device, format!("{key}:stat"), open, 60.0).await? else {
        return Ok(Err(unavailable()));
    };
    if let Some(refusal) = error_of(&meta) {
        return Ok(Err(refusal));
    }
    let (Some(size), Some(transfer)) = (meta["size"].as_u64(), meta["transfer_id"].as_str()) else {
        return Ok(Err(unavailable()));
    };
    let mut bytes = Vec::new();
    let mut refusal = None;
    if size > MAX_BYTES as u64 {
        refusal = Some(said(
            "workspace_media_too_large",
            "文件超过 20 MiB，本次没有读取",
        ));
    }
    while refusal.is_none() && (bytes.len() as u64) < size {
        let read = json!({"resource":"file","action":"read","arguments":
            {"transfer_id":transfer,"version":meta["version"],"offset":bytes.len()}});
        let id = format!("{key}:read:{}", bytes.len());
        match ask(store, device, id, read, 30.0).await? {
            Answer::Said(part) if error_of(&part).is_none() => {
                let data = STANDARD.decode(part["data_base64"].as_str().unwrap_or_default())?;
                if data.is_empty() || (bytes.len() + data.len()) as u64 > size {
                    refusal = Some(said("file_changed", "文件在读取期间改变，请重新读取"));
                } else {
                    bytes.extend(data);
                }
            }
            Answer::Said(part) => {
                refusal = error_of(&part);
            }
            _ => refusal = Some(unavailable()),
        }
    }
    let close = json!({"resource":"file","action":"release","arguments":{"transfer_id":transfer}});
    ask(store, device, format!("{key}:release"), close, 10.0).await?;
    if let Some(refusal) = refusal {
        return Ok(Err(refusal));
    }
    let file = Snapshot::new(bytes)?;
    if meta["sha256"] != file.digest.as_str() {
        return Ok(Err(said("file_changed", "文件在读取期间改变，请重新读取")));
    }
    Ok(Ok(file))
}

struct Call<'a> {
    store: &'a Store,
    request: &'a calls::Request,
    generation: &'a str,
    handle: &'a str,
}
impl Call<'_> {
    async fn perform(&self) -> Result<Outcome> {
        let args = &self.request.args;
        let device = args["device_id"].as_str();
        match Method::from_rpc(&self.request.name).ok_or("unknown Manager method")? {
            Method::Copy => self.copy(device, args["to_device"].as_str()).await,
            method => {
                let device = device.ok_or("a computer is required")?;
                match method {
                    Method::Exec => self.exec(device).await,
                    Method::Read => self.read(device).await,
                    Method::Control => self.control(device).await,
                    Method::Environment => self.status(device).await,
                    Method::MediaRead => self.view(device).await,
                    _ => self.screen(device).await,
                }
            }
        }
    }

    async fn ask(&self, device: &str, id: String, command: Value, seconds: f64) -> Result<Answer> {
        ask(self.store, device, id, command, seconds).await
    }

    /// The model's own arguments for the Connector, without what named the computer.
    fn arguments(&self, without: &[&str]) -> Value {
        let mut args = self.request.args.clone();
        if let Some(map) = args.as_object_mut() {
            map.retain(|k, _| {
                !matches!(k.as_str(), "device_id" | "principal") && !without.contains(&k.as_str())
            });
        }
        args
    }

    async fn status(&self, device: &str) -> Result<Outcome> {
        let command = json!({"resource":"terminal","action":"status","arguments":{}});
        Ok(
            match self
                .ask(device, format!("{}:status", self.handle), command, 15.0)
                .await?
            {
                Answer::Said(mut value) => match error_of(&value) {
                    Some((code, message)) => Outcome::Refused(code, message),
                    None => {
                        value["device_id"] = json!(device);
                        Outcome::Done(value)
                    }
                },
                _ => refused("device_offline", "这台电脑不在线"),
            },
        )
    }

    async fn exec(&self, device: &str) -> Result<Outcome> {
        // The handle is the original request and names its one run. What becomes of it when its Work
        // finishes is the Host's to keep, not the Connector's.
        let run = self.handle;
        let command = json!({"resource":"terminal","action":"exec","run_id":run,
            "arguments":self.arguments(&["on_finish"])});
        let mut value = match self.ask(device, run.into(), command, 15.0).await? {
            Answer::Said(value) => value,
            Answer::Unsent => return Ok(refused("device_offline", OFFLINE)),
            Answer::Lost => {
                // Looked up in the Connector's journal, never sent again.
                let lookup = json!({"resource":"terminal","action":"get","run_id":run,
                    "arguments":{"operation_id":run}});
                match self.ask(device, format!("{run}:get"), lookup, 10.0).await? {
                    Answer::Said(value)
                        if error_of(&value).is_none() && value["status"] != "not_found" =>
                    {
                        value
                    }
                    _ => return Ok(Outcome::Unknown),
                }
            }
        };
        let ran =
            value["admitted"] == true || value["admitted"] != false && value["exit_code"].is_i64();
        if let Some((code, message)) = error_of(&value)
            && value["pending"] != true
            && !ran
        {
            return Ok(Outcome::Refused(code, message));
        }
        if value["status"] == "unknown" || !value.is_object() {
            return Ok(Outcome::Unknown);
        }
        if value["pending"] == true {
            let first = json!({"resource":"terminal","action":"read","run_id":run,
                "arguments":{"wait_seconds":FIRST_RESULT}});
            // Without this observation the admitted run stands as admitted.
            if let Answer::Said(seen) = self
                .ask(
                    device,
                    format!("{run}:first-read"),
                    first,
                    FIRST_RESULT + 10.0,
                )
                .await?
                && seen["run_id"] == run
            {
                for (key, fact) in seen.as_object().into_iter().flatten() {
                    // What the start itself established stays as it said.
                    if !(matches!(key.as_str(), "admitted" | "shell" | "cwd")
                        && value.get(key).is_some())
                    {
                        value[key] = fact.clone();
                    }
                }
            }
        }
        value["run_id"] = json!(run);
        value["device_id"] = json!(device);
        Ok(Outcome::Done(value))
    }

    async fn read(&self, device: &str) -> Result<Outcome> {
        let wait = self.request.args["wait_seconds"].as_f64().unwrap_or(0.0);
        let command = json!({"resource":"terminal","action":"read","run_id":self.request.args["run_id"],
            "arguments":self.arguments(&["run_id"])});
        Ok(
            match self
                .ask(device, self.handle.into(), command, wait + 15.0)
                .await?
            {
                Answer::Said(value) => self.reported(device, value),
                _ => refused(
                    "device_offline",
                    "这台电脑的连接器不在线；这不代表原命令失败",
                ),
            },
        )
    }

    async fn control(&self, device: &str) -> Result<Outcome> {
        let args = &self.request.args;
        let command = json!({"resource":"terminal","action":args["action"],"run_id":args["run_id"],
            "arguments":{"text":args["text"].as_str().unwrap_or_default()}});
        Ok(
            match self.ask(device, self.handle.into(), command, 15.0).await? {
                Answer::Said(value) if value["status"] == "unknown" => Outcome::Unknown,
                Answer::Said(value) => self.reported(device, value),
                Answer::Unsent => refused("device_offline", OFFLINE),
                Answer::Lost => Outcome::Unknown,
            },
        )
    }

    /// What a computer says of the run this call names.
    fn reported(&self, device: &str, mut value: Value) -> Outcome {
        let run = &self.request.args["run_id"];
        if value["status"] == "not_found" || value.get("run_id").is_some_and(|r| r != run) {
            return refused("run_not_found", "没有这个命令 id；用 run_command 返回的 id");
        }
        if value.get("run_id").is_none()
            && let Some((code, message)) = error_of(&value)
        {
            return Outcome::Refused(code, message);
        }
        value["run_id"] = run.clone();
        value["device_id"] = json!(device);
        Outcome::Done(value)
    }

    async fn screen(&self, device: &str) -> Result<Outcome> {
        let args = &self.request.args;
        let computer = self.request.name == Method::Computer.rpc();
        let action = args["action"].as_str().unwrap_or_default();
        if computer {
            let known: Option<String> =
                sqlx::query_scalar("SELECT capabilities FROM agent_links WHERE device=?")
                    .bind(device)
                    .fetch_optional(self.store.readers())
                    .await?;
            let known: Value = serde_json::from_str(known.as_deref().unwrap_or("{}"))?;
            if known["computer"].is_object() {
                let has = known["computer"]["features"].as_array();
                let missing: Vec<&str> = features(args)
                    .into_iter()
                    .filter(|f| !has.is_some_and(|has| has.iter().any(|h| h == f)))
                    .collect();
                if !missing.is_empty() {
                    return Ok(Outcome::Refused(
                        "device_not_supported".into(),
                        format!(
                            "这台电脑的连接器版本过旧，不支持本次用到的 {}，动作没有执行；请本人更新连接器",
                            missing.join("、")
                        ),
                    ));
                }
            }
        }
        let read = if computer {
            matches!(action, "screenshot" | "resume" | "zoom" | "elements")
        } else {
            matches!(action, "snapshot" | "screenshot")
        };
        let command = json!({"resource":if computer{"computer"}else{"browser"},"action":action,
            "arguments":self.arguments(&["action"])});
        let mut value = match self.ask(device, self.handle.into(), command, 120.0).await? {
            Answer::Said(value) => value,
            Answer::Lost if !read => return Ok(Outcome::Unknown),
            _ => return Ok(refused("device_offline", "这台电脑不在线，动作没有执行")),
        };
        if value["status"] == "unknown" {
            return Ok(Outcome::Unknown);
        }
        if let Some((code, message)) = error_of(&value) {
            return Ok(if code == "invalid_resource" {
                refused(
                    "device_not_supported",
                    "这台电脑的连接器版本过旧，不能操作屏幕或浏览器；请本人更新 Yuki 桌面端",
                )
            } else {
                Outcome::Refused(code, message)
            });
        }
        let map = value.as_object_mut().ok_or("invalid Connector result")?;
        for key in [
            "status",
            "state_sequence",
            "admitted",
            "pending",
            "reason",
            "error_type",
            "details",
        ] {
            map.remove(key);
        }
        if let Some(image) = map.remove("image")
            && let Some(path) = image["path"].as_str()
        {
            // The action stays a fact even when its picture cannot be read.
            let shown = match self.fetch(device, path).await? {
                Ok(file) => self.publish(&file).await.ok(),
                Err(_) => None,
            };
            match shown {
                Some(picture) => map.insert("images".into(), json!([picture])),
                None => map.insert("media_error".into(), json!("image_unavailable")),
            };
        }
        map.insert("device_id".into(), json!(device));
        Ok(Outcome::Done(value))
    }

    async fn view(&self, device: &str) -> Result<Outcome> {
        let path = &self.request.args["path"];
        let file = match self
            .fetch(device, path.as_str().ok_or("a path is required")?)
            .await?
        {
            Ok(file) => file,
            Err(refusal) => return Ok(refusal),
        };
        let mime = crate::media::mime(&file);
        let mut out = if mime.starts_with("image/") {
            json!({"state":"image","images":[self.publish(&file).await?]})
        } else {
            crate::media::tools::material(&file, mime, false)
        };
        out["path"] = path.clone();
        out["device_id"] = json!(device);
        out["mime"] = json!(mime);
        out["sha256"] = json!(file.digest);
        out["size"] = json!(file.data.len());
        Ok(Outcome::Done(out))
    }

    /// Store a picture as this call's own media, as a plugin does with media.publish.
    async fn publish(&self, file: &Snapshot) -> Result<Value> {
        let mut stored = Value::Null;
        for (index, part) in file.data.chunks(16384).enumerate() {
            let params = json!({"handle":self.handle,"key":"screen","filename":"screen","kind":"image",
                "mime":crate::media::mime(file),"digest":file.digest,"size":file.data.len(),
                "offset":index*16384,"bytes":STANDARD.encode(part)});
            stored = write(
                self.store,
                Change::Callback(
                    self.request.plugin.clone(),
                    self.generation.into(),
                    "media.publish".into(),
                    params,
                    None,
                ),
            )
            .await?;
        }
        if stored["complete"] != true {
            return Err("picture is incomplete".into());
        }
        Ok(json!({"artifact_id":stored["artifact_id"],"version":stored["version"]}))
    }

    async fn fetch(
        &self,
        device: &str,
        path: &str,
    ) -> Result<std::result::Result<Snapshot, Outcome>> {
        let fetched = fetch(self.store, self.handle, device, path).await?;
        Ok(fetched.map_err(|(code, message)| Outcome::Refused(code, message)))
    }

    /// Copy one whole file, with a computer at one end or at both.
    async fn copy(&self, from: Option<&str>, to: Option<&str>) -> Result<Outcome> {
        let args = &self.request.args;
        let source = if let Some(device) = from {
            match self
                .fetch(device, args["path"].as_str().ok_or("a path is required")?)
                .await?
            {
                Ok(file) => file,
                Err(refusal) => return Ok(refusal),
            }
        } else if let Some(path) = args["path"].as_str() {
            match devices_api::environment_file(path).await {
                Ok(Some(data)) => Snapshot::new(data)?,
                Ok(None) => {
                    return Ok(refused(
                        "sandbox_unavailable",
                        "Yuki 的环境没有配置，未复制",
                    ));
                }
                Err(error) => {
                    return Ok(Outcome::Refused(
                        error.to_string(),
                        "没有从 Yuki 的环境读到这个文件，未复制".into(),
                    ));
                }
            }
        } else {
            // The file the open of this call selected, at the version it froze.
            let bytes: Option<Vec<u8>> = sqlx::query_scalar("SELECT b.bytes FROM host_media_selected s JOIN media_objects b ON b.digest=s.digest WHERE s.handle=?")
                .bind(self.handle)
                .fetch_optional(self.store.readers())
                .await?;
            match bytes {
                Some(bytes) => Snapshot::new(bytes)?,
                None => {
                    return Ok(refused(
                        "artifact_unavailable",
                        "这个文件现在读不到，未复制",
                    ));
                }
            }
        };
        let destination = args["destination"]
            .as_str()
            .ok_or("a destination is required")?;
        let Some(device) = to else {
            let wire = json!({"destination":destination,"source_key":args["source_key"],
                "size":source.data.len(),"sha256":source.digest});
            let result = devices_api::environment_write(wire, &source.data, self.handle).await?;
            return Ok(match result {
                None => refused("sandbox_unavailable", "Yuki 的环境暂时连不上，未复制"),
                Some(value) if value["uncertain"] == true => Outcome::Unknown,
                Some(value) => match error_of(&value) {
                    Some((code, message)) => Outcome::Refused(code, message),
                    None => Outcome::Done(value),
                },
            });
        };
        let size = source.data.len();
        let mut offset = 0;
        loop {
            let part = &source.data[offset..size.min(offset + PART)];
            let next = offset + part.len();
            let command = json!({"resource":"file","action":"write","arguments":{"path":destination,
                "transfer_id":self.handle,"offset":offset,"data_base64":STANDARD.encode(part),
                "final":next==size,"size":size,"sha256":source.digest}});
            let id = format!("{}:write:{offset}", self.handle);
            let mut value = match self.ask(device, id, command, 60.0).await? {
                Answer::Said(value) => value,
                Answer::Unsent if offset == 0 => {
                    return Ok(refused("device_offline", "这台电脑不在线，未复制"));
                }
                _ => return Ok(Outcome::Unknown),
            };
            if let Some((code, message)) = error_of(&value) {
                return Ok(Outcome::Refused(code, message));
            }
            if value["status"] == "succeeded" {
                value["device_id"] = json!(device);
                return Ok(Outcome::Done(value));
            }
            // An earlier part's receipt may say unknown; the recorded offset confirms it.
            if next == size || value["next_offset"] != next {
                return Ok(Outcome::Unknown);
            }
            offset = next;
        }
    }
}
