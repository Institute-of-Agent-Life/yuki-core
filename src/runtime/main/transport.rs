use super::{Change, Config, write};
use crate::{
    Result,
    model::{
        attempt::{self, Action},
        chain,
        chat::Task,
    },
    runtime::effects::{self, Outcome},
    store::Store,
    tools::{
        contract::{Builtin, Method, PAGE_READER},
        lower::{self, Request},
    },
};
use serde_json::{Value, json};
use sqlx::Row;

use std::{path::Path, sync::Arc};
use tokio::sync::watch;

#[derive(Clone)]
struct Intent {
    ordinal: i64,
    operation_id: String,
    action: String,
    target: String,
    payload: String,
}
impl Intent {
    fn name(&self) -> &str {
        if self.action == "external" {
            &self.target
        } else {
            &self.action
        }
    }
}
#[derive(Clone)]
struct Dispatch {
    store: Store,
    cfg: Config,
    client: reqwest::Client,
    exec: String,
    actor: String,
    hub: crate::gateway::qq::Hub,
}
impl Dispatch {
    /// `read` says that the call changes nothing.
    async fn one(self, t: Intent, read: bool) -> Result<()> {
        let Self {
            store,
            cfg,
            client,
            exec,
            actor,
            hub,
        } = self;
        let id = t.operation_id;
        if store
            .write(crate::store::Mutation::ToolBudget(
                exec.clone(),
                actor.clone(),
                id.clone(),
                read,
            ))
            .await?
            != true
        {
            return Ok(());
        }
        let state: String =
            sqlx::query_scalar("SELECT state FROM operations WHERE namespace=? AND operation_id=?")
                .bind(&exec)
                .bind(&id)
                .fetch_one(store.readers())
                .await?;
        if matches!(state.as_str(), "confirmed" | "failed") {
            return Ok(());
        }
        // v63 kept a local get or put in `action` and its data key in `target`.
        let name = if t.action == "external" {
            t.target.as_str()
        } else {
            t.action.as_str()
        };
        if actor.starts_with("proactive:") {
            let code = {
                let mut db = store.readers().acquire().await?;
                super::watchdog::refusal(&mut db, &exec, name, &t.payload).await?
            };
            if let Some(code) = code {
                let refusal = crate::tools::contract::Refusal::new(
                    code,
                    "这次主动私聊只汇报，不执行操作；对方同意后会在普通对话里处理。",
                );
                return crate::tools::refuse(&store, &exec, &actor, &id, &refusal).await;
            }
        }
        if crate::tools::contract::retired(name) {
            // A paid call under a retired name, v63's local get and put included, settles
            // without running: judged by its original name before anything local runs.
            let refusal = crate::tools::contract::Refusal::new(
                "tool_contract_retired",
                format!("{name} 已退役，未执行"),
            );
            return crate::tools::refuse(&store, &exec, &actor, &id, &refusal).await;
        }
        if t.action != "external" {
            effects::invoke(
                &store,
                effects::Action::Local {
                    execution: exec,
                    actor,
                    id,
                },
            )
            .await?;
            return Ok(());
        }
        let Some(tool) = Builtin::from_name(&t.target) else {
            // Plugin tools, and internal effects such as notification parts, keep their provider.
            let args = serde_json::from_str(&t.payload)?;
            return Effect {
                store,
                cfg,
                client,
                exec,
                actor,
                id,
            }
            .provide(&t.target, args)
            .await;
        };
        let original: Value = serde_json::from_str(&t.payload)?;
        let request = match lower::lower(tool, &original) {
            Ok(request) => request,
            Err(refusal) => {
                return crate::tools::refuse(&store, &exec, &actor, &id, &refusal).await;
            }
        };
        let effect = Effect {
            store,
            cfg,
            client,
            exec,
            actor,
            id,
        };
        let Effect {
            store,
            cfg,
            exec,
            actor,
            id,
            ..
        } = &effect;
        match request {
            Request::View(_) => {
                crate::media::perform(store, cfg, &hub, exec, actor, id).await?;
            }
            Request::Draw(request) => {
                crate::model::drawing::perform(store, &hub, exec, actor, id, &request).await?;
            }
            // A drawing's id is read and waited for like a command's; no Manager knows it.
            Request::Sandbox(Method::Read | Method::Control, ref wire)
                if crate::model::drawing::readable(
                    store,
                    exec,
                    actor,
                    wire["run_id"].as_str().unwrap_or_default(),
                )
                .await? =>
            {
                use crate::model::drawing;
                if tool == Builtin::ControlCommand {
                    return crate::tools::refuse(
                        store,
                        exec,
                        actor,
                        id,
                        &drawing::uncontrollable(),
                    )
                    .await;
                }
                let run = wire["run_id"].as_str().unwrap_or_default();
                let wait = wire["wait_seconds"]
                    .as_f64()
                    .unwrap_or(0.0)
                    .clamp(0.0, 30.0);
                drawing::read(
                    store,
                    (exec, actor, id),
                    run,
                    std::time::Duration::from_secs_f64(wait),
                )
                .await?;
            }
            Request::SearchMemory(q) => {
                crate::memory::search_tool::perform(store, exec, actor, id, &q).await?;
            }
            Request::Memory(_) => crate::memory::tools::perform(store, exec, actor, id).await?,
            Request::Work(_) | Request::Schedule(_) => {
                crate::work::perform(store, cfg, exec, actor, id).await?;
            }
            Request::Search(q)
                if q.url.is_some() && effect.provider(PAGE_READER).await?.is_some() =>
            {
                return effect.provide(PAGE_READER, original).await;
            }
            Request::Search(q) if cfg.bridge_search => {
                crate::model::search::tool(
                    store,
                    exec,
                    actor,
                    id,
                    q,
                    cfg.bridge_search_limit.map(|limit| {
                        crate::settings::get()
                            .context
                            .search_results
                            .unwrap_or(limit)
                    }),
                )
                .await?
            }
            Request::Chat(q) => {
                if let Err(error) = crate::history::query::original::run(
                    store,
                    &hub,
                    exec,
                    actor,
                    q,
                    Some(id.as_str()),
                )
                .await
                {
                    match error.downcast_ref::<crate::tools::contract::Refusal>() {
                        Some(refusal) => {
                            crate::tools::refuse(store, exec, actor, id, refusal).await?;
                        }
                        None => {
                            crate::tools::reject(store, exec, actor, id, error.to_string()).await?;
                        }
                    }
                }
            }
            request @ (Request::Members(_)
            | Request::Contacts(_)
            | Request::Status
            | Request::Manage(_)
            | Request::ShortNote(_)
            | Request::ReadResult(_)) => {
                crate::tools::perform(store, exec, actor, id, request).await?;
            }
            Request::Recall => {
                if let Some(host) = &store.host
                    && host.recall(store, exec, actor, id).await?
                {
                    return Ok(());
                }
                crate::social::recall::perform(store, &hub, exec, actor, id).await?;
            }
            Request::Send if cfg.binding_endpoint.is_none() => {
                let delivery: Result<()> = async {
                    crate::media::freeze_send_path(store, exec, actor, id, &t.payload).await?;
                    use crate::host::personal;
                    let moved = personal::delivery::settled(store, exec, actor, id).await?;
                    if moved.is_some_and(|d| matches!(d.platform.as_str(), "app" | "acp")) {
                        personal::write(
                            store,
                            personal::Request::PublishWork(
                                exec.to_string(),
                                actor.to_string(),
                                id.to_string(),
                            ),
                        )
                        .await?;
                        return Ok(());
                    }
                    if let Some(host) = &store.host
                        && host.deliver(store, exec, actor, id).await?.is_some()
                    {
                        return Ok(());
                    }
                    crate::media::prepare_host_delivery(store, exec, actor, id, &t.payload).await?;
                    let result = crate::social::deliver(store, &hub, exec, id, actor).await?;
                    if !matches!(
                        result["state"].as_str(),
                        Some("confirmed" | "failed" | "unknown")
                    ) {
                        return Err("original social receipt pending".into());
                    }
                    Ok(())
                }
                .await;
                if let Err(err) = delivery {
                    let refusal =
                        if let Some(r) = err.downcast_ref::<crate::tools::contract::Refusal>() {
                            r.clone()
                        } else if let Some(refused) =
                            err.downcast_ref::<crate::social::destination::Refused>()
                        {
                            crate::tools::contract::Refusal::new(refused.0, refused.told())
                        } else {
                            return Err(err);
                        };
                    let receipt =
                        crate::tools::refuse_receipt(store, exec, actor, id, &refusal).await?;
                    if receipt["state"] != "failed" {
                        return Err(err);
                    }
                }
            }
            Request::Sandbox(method, mut wire) => {
                let provider = effect.provider(method.rpc()).await?;
                if method == Method::Exec && wire.get("secrets").is_some() {
                    // Private values go to an installed Manager's own environment, never to an effect
                    // peer or a person's computer.
                    let refusal = if provider.is_none() {
                        Some((
                            "private_input_unavailable",
                            "当前没有可验证的本人私有输入授权，未执行",
                        ))
                    } else if wire.get("device_id").is_some() {
                        Some(("secret_local_only", "密钥只在 Yuki 自己的电脑使用。"))
                    } else {
                        None
                    };
                    if let Some((code, message)) = refusal {
                        let refusal = crate::tools::contract::Refusal::new(code, message);
                        return crate::tools::refuse(store, exec, actor, id, &refusal).await;
                    }
                }
                if matches!(method, Method::Read | Method::Control)
                    && provider.is_some()
                    && let Some(run) = wire["run_id"].as_str().map(str::to_owned)
                {
                    // A command started on a person's computer is read and controlled there.
                    let device = crate::host::personal::device_link::run_device(
                        &mut *store.readers().acquire().await?,
                        &run,
                    )
                    .await?;
                    if let Some(device) = device {
                        wire["device_id"] = json!(device);
                    }
                }
                if matches!(method, Method::Computer | Method::Browser) && provider.is_some() {
                    let refusal = screen_refusal(store, exec, method, &wire).await?;
                    if let Some(refusal) = refusal {
                        return crate::tools::refuse(store, exec, actor, id, &refusal).await;
                    }
                    let work: Option<String> =
                        sqlx::query_scalar("SELECT work_id FROM executions WHERE id=?")
                            .bind(exec)
                            .fetch_one(store.readers())
                            .await?;
                    // Whose tabs and input these are, and the picture's final size: the
                    // environment produces it and nothing here rescales it.
                    wire["owner"] = json!(work);
                    // A deployment's own limits are already in the call.
                    if wire.get("max_dimension").is_none() {
                        wire["max_dimension"] = json!(SCREENSHOT_MAX_DIMENSION);
                        wire["max_pixels"] = json!(SCREENSHOT_MAX_PIXELS);
                    }
                }
                // A sandbox tool runs as its Manager method from an installed plugin, or at the
                // configured effect peer that stands in for one.
                if provider.is_some() || cfg.binding_endpoint.is_some() {
                    // A computer the call names must be the requester's own, proven before
                    // anything is sent; the Manager is told whose it is.
                    let devices = crate::host::devices::owner(
                        &mut *store.readers().acquire().await?,
                        exec,
                        &wire,
                    )
                    .await?;
                    match devices {
                        crate::host::devices::Devices::None => {}
                        crate::host::devices::Devices::Owned(person) => {
                            wire["principal"] = json!(person)
                        }
                        crate::host::devices::Devices::Refused => {
                            let refusal = crate::tools::contract::Refusal::new(
                                "device_not_authorized",
                                "本轮无法使用指定设备，操作没有产生效果。请用 get_tasks(agents={}) 查看可用设备。如果自己的设备未列出，请在 Yuki Desktop 中重新连接。",
                            );
                            return crate::tools::refuse(store, exec, actor, id, &refusal).await;
                        }
                    }
                }
                // A Manager's terminal scope is the server's own. A command on the owner's
                // computer runs only through the Manager holding an open connection to it.
                if matches!(method, Method::Exec | Method::Read | Method::Control)
                    && let Some(device) = wire["device_id"].as_str()
                {
                    let mut db = store.readers().acquire().await?;
                    let reached = match &provider {
                        Some(plugin) => {
                            crate::host::personal::device_link::linked(&mut db, device).await?
                                || method == Method::Exec
                                    && crate::host::personal::connector::live(
                                        &mut db, plugin, device,
                                    )
                                    .await?
                        }
                        None => false,
                    };
                    drop(db);
                    if !reached {
                        return effect.unavailable(tool).await;
                    }
                }
                if provider.is_some() || cfg.binding_endpoint.is_some() {
                    // media.open serves a cached original. A manual copy can be the first
                    // consumer of a chat attachment and must not require a model inspection.
                    if method == Method::Copy
                        && state == "intent"
                        && let Some(plugin) = provider.as_deref()
                        && let (Some(event), Some(slot)) = (
                            wire["media"]["event"].as_i64(),
                            wire["media"]["slot"].as_i64(),
                        )
                        && sqlx::query_scalar::<_, bool>(
                            "SELECT EXISTS(SELECT 1 FROM host_installations i,json_each(i.grants) g
                             WHERE i.plugin=? AND i.online AND g.value='media.open')",
                        )
                        .bind(plugin)
                        .fetch_one(store.readers())
                        .await?
                        && let Err(error) =
                            crate::media::acquire(store, &hub, exec, actor, event, slot, None).await
                    {
                        let unavailable = crate::tools::contract::Refusal::new(
                            "attachment_unavailable",
                            "附件原件暂时取不到，未复制",
                        );
                        let refusal = error.downcast_ref().unwrap_or(&unavailable);
                        return crate::tools::refuse(store, exec, actor, id, refusal).await;
                    }
                    // A copied artifact is the version this execution may read, or nothing.
                    if let Some(artifact) = wire["media"]["artifact_id"].as_str().map(str::to_owned)
                    {
                        let version: Option<String> = sqlx::query_scalar("SELECT v.digest FROM media_versions v JOIN media_version_readers r ON r.version=v.id WHERE v.id=? AND r.reader=? AND v.digest IS NOT NULL")
                            .bind(&artifact).bind(exec).fetch_optional(store.readers()).await?;
                        let Some(version) = version else {
                            let refusal = crate::tools::contract::Refusal::new(
                                "artifact_unavailable",
                                "这个文件不在本轮可读的范围内，未复制",
                            );
                            return crate::tools::refuse(store, exec, actor, id, &refusal).await;
                        };
                        wire["media"]["version"] = json!(version);
                    }
                    return effect.provide(method.rpc(), wire).await;
                }
                return effect.unavailable(tool).await;
            }
            Request::Send | Request::Search(_) => {
                // Without its own backend here, the configured effect peer runs the model's call.
                if cfg.binding_endpoint.is_some() {
                    return effect.provide(tool.name(), original).await;
                }
                return effect.unavailable(tool).await;
            }
        }
        Ok(())
    }
}
/// Upstream's defaults of COMPUTER_SCREENSHOT_MAX_DIMENSION and COMPUTER_SCREENSHOT_MAX_PIXELS.
const SCREENSHOT_MAX_DIMENSION: u32 = 1568;
const SCREENSHOT_MAX_PIXELS: u32 = 1_150_000;

/// A screen action refused before anything is sent (upstream _screen_action).
async fn screen_refusal(
    store: &Store,
    exec: &str,
    method: crate::tools::contract::Method,
    wire: &Value,
) -> Result<Option<crate::tools::contract::Refusal>> {
    use crate::tools::contract::{Method, Refusal};
    if method != Method::Computer {
        return Ok(None);
    }
    let action = wire["action"].as_str().unwrap_or_default();
    if wire.get("device_id").is_some()
        && matches!(action, "paste" | "wake" | "sleep" | "snapshot" | "restore")
    {
        return Ok(Some(Refusal::new(
            "device_not_supported",
            "paste、wake、sleep、snapshot、restore 只作用于 Yuki 自己的电脑，省略 device",
        )));
    }
    if matches!(action, "snapshot" | "restore")
        && !crate::host::devices::administrator(&mut *store.readers().acquire().await?, exec)
            .await?
    {
        return Ok(Some(Refusal::new(
            "permission_denied",
            "整机快照与还原仅限超级管理员",
        )));
    }
    Ok(None)
}

/// One effect handed to its provider: an installed plugin tool, or else the configured peer.
struct Effect {
    store: Store,
    cfg: Config,
    client: reqwest::Client,
    exec: String,
    actor: String,
    id: String,
}
impl Effect {
    async fn unavailable(self, tool: Builtin) -> Result<()> {
        let refusal = crate::tools::contract::Refusal::new(
            "not_supported",
            format!("{} 在本部署没有提供者，未执行", tool.name()),
        );
        crate::tools::refuse(&self.store, &self.exec, &self.actor, &self.id, &refusal).await
    }
    /// The installed plugin the execution's frozen manifest names for a Manager method.
    async fn provider(&self, name: &str) -> Result<Option<String>> {
        let body: Option<String> = sqlx::query_scalar("SELECT m.body FROM tool_manifests m JOIN execution_tool_views v USING(revision) WHERE v.execution=?")
            .bind(&self.exec)
            .fetch_optional(self.store.readers())
            .await?;
        Ok(match body {
            Some(body) => crate::tools::registry::frozen(&body)?
                .method(name)
                .and_then(|t| t.provider.as_ref())
                .map(|p| p.id.clone()),
            None => None,
        })
    }
    async fn provide(self, name: &str, args: Value) -> Result<()> {
        let Self {
            store,
            cfg,
            client,
            exec,
            actor,
            id,
        } = self;
        if let Some(host) = &store.host {
            let delegated = host
                .tool(&store, &exec, &id, name, args.clone(), cfg.vision_input)
                .await;
            match delegated {
                Ok(Some(receipt)) => {
                    if !matches!(
                        receipt["state"].as_str(),
                        Some("confirmed" | "failed" | "unknown")
                    ) {
                        return Err("original plugin effect pending".into());
                    }
                    return Ok(());
                }
                Err(error) => {
                    let state: String = sqlx::query_scalar(
                        "SELECT state FROM operations WHERE namespace=? AND operation_id=?",
                    )
                    .bind(&exec)
                    .bind(&id)
                    .fetch_one(store.readers())
                    .await?;
                    if state == "intent" {
                        if let Some(refusal) =
                            error.downcast_ref::<crate::tools::contract::Refusal>()
                        {
                            return crate::tools::refuse(&store, &exec, &actor, &id, refusal).await;
                        }
                        return crate::tools::reject(&store, &exec, &actor, &id, error.to_string())
                            .await;
                    }
                    return Err(error);
                }
                Ok(None) => {}
            }
        }
        // A missing direct reader never hands the URL to a different provider.
        if name == PAGE_READER {
            return crate::tools::reject(
                &store,
                &exec,
                &actor,
                &id,
                "page_reader_unavailable".into(),
            )
            .await;
        }
        let endpoint = cfg
            .binding_endpoint
            .as_ref()
            .ok_or("external binding unavailable")?;
        let grant = effects::invoke(
            &store,
            effects::Action::Dispatch {
                execution: exec.clone(),
                id: id.clone(),
                actor,
            },
        )
        .await?;
        if grant["dispatch_now"] == true {
            let call = json!({"execution":exec,"operation":id,"tool":name,"arguments":args});
            let response = client
                .post(endpoint)
                .header("Content-Type", "application/json")
                .body(call.to_string())
                .send()
                .await;
            let data = match response {
                Ok(r) if r.status().is_success() => r
                    .text()
                    .await
                    .ok()
                    .and_then(|raw| serde_json::from_str::<Value>(&raw).ok()),
                _ => None,
            };
            effects::invoke(
                &store,
                effects::Action::Settle {
                    execution: exec,
                    id,
                    outcome: if data.is_some() {
                        Outcome::Confirmed
                    } else {
                        Outcome::Unknown
                    },
                    result: data.unwrap_or(Value::Null).to_string(),
                },
            )
            .await?;
        }
        Ok(())
    }
}
async fn pair(
    store: &Store,
    cfg: &Config,
    client: &reqwest::Client,
    exec: &str,
    logical: &str,
    actor: &str,
    hub: &crate::gateway::qq::Hub,
) -> Result<()> {
    let intents=sqlx::query("SELECT i.ordinal,i.operation_id,o.action,o.target,o.payload FROM model_tool_intents i JOIN operations o ON o.namespace=i.execution AND o.operation_id=i.operation_id WHERE i.logical=? AND i.paired_receipt IS NULL ORDER BY i.ordinal")
        .bind(logical).try_map(|r:sqlx::sqlite::SqliteRow|Ok(Intent{ordinal:r.try_get("ordinal")?,operation_id:r.try_get("operation_id")?,action:r.try_get("action")?,target:r.try_get("target")?,payload:r.try_get("payload")?})).fetch_all(store.readers()).await?;
    let frozen:Option<String>=sqlx::query_scalar("SELECT m.body FROM tool_manifests m JOIN execution_tool_views v USING(revision) WHERE v.execution=?").bind(exec).fetch_optional(store.readers()).await?;
    // Prior activations without a frozen execution revision retain their serial order.
    let frozen = frozen
        .as_deref()
        .map(crate::tools::registry::frozen)
        .transpose()?;
    let safe = |t: &Intent| {
        frozen
            .as_ref()
            .and_then(|m| m.get(t.name()))
            .is_some_and(|entry| entry.parallel_read)
    };
    let dispatch = Dispatch {
        store: store.clone(),
        cfg: cfg.clone(),
        client: client.clone(),
        exec: exec.into(),
        actor: actor.into(),
        hub: hub.clone(),
    };
    let mut start = 0;
    while start < intents.len() {
        let end = if safe(&intents[start]) {
            start + intents[start..].iter().take_while(|t| safe(t)).count()
        } else {
            start + 1
        };
        let width = crate::settings::get().tooling.parallel;
        crate::tools::batch::execute(&intents[start..end], width, |intent: Intent| {
            let read = safe(&intent);
            dispatch.clone().one(intent, read)
        })
        .await?;
        #[cfg(test)]
        if intents[start..end].iter().any(|t| t.name() == "send") {
            crate::store::tests::commit_barrier("delivered-before-pair").await;
        }
        for t in &intents[start..end] {
            attempt::invoke(
                store,
                Action::Pair {
                    logical: logical.into(),
                    ordinal: t.ordinal,
                },
            )
            .await?;
        }
        start = end;
    }
    #[cfg(test)]
    crate::store::tests::commit_barrier("paired-before-normal-observation").await;
    Ok(())
}

/// How long a send waiting for its offline receiver sleeps before it looks again.
const RECONNECT_MS: i64 = 500;

pub async fn run(
    store: &Store,
    cfg: &Arc<Config>,
    client: &reqwest::Client,
    data: &Path,
    exec: &str,
    mut cancel: watch::Receiver<bool>,
    hub: &crate::gateway::qq::Hub,
) -> Result<()> {
    let mut audio_deadline = None;
    // Files a request of this turn can no longer show. They stay out of it, so they are not asked for again.
    let mut gone = std::collections::HashMap::new();
    let soul_file = crate::settings::get().directories.soul_file(data);
    loop {
        if *cancel.borrow() {
            return Ok(());
        }
        let audio = if let Some(processor) = cfg.audio_processor.as_deref() {
            let deadline = *audio_deadline.get_or_insert_with(|| {
                tokio::time::Instant::now()
                    + crate::settings::get()
                        .audio
                        .timeout
                        .unwrap_or(std::time::Duration::from_secs(8))
            });
            tokio::select! {
                _ = cancel.changed() => return Ok(()),
                result = super::audio::prepare(store, hub, exec, processor, deadline) => Some(result?),
            }
        } else {
            None
        };
        let soul = std::fs::read_to_string(&soul_file)?;
        crate::media::changed_files(store, exec, &mut gone).await?;
        let next = Change::Prepare(exec.to_owned(), soul, audio, gone.clone());
        let step = write(store, cfg, next).await?;
        if step["audio_input_changed"] == true {
            continue;
        }
        audio_deadline = None;
        #[cfg(test)]
        if step["admitted"] == true {
            crate::store::tests::commit_barrier("host-admitted").await;
        }
        if step.is_null() {
            return Ok(());
        }
        if step["compact_committed"] == true {
            continue;
        }
        if let Some(logical) = step["pair"].as_str() {
            let paired = pair(
                store,
                cfg,
                client,
                exec,
                logical,
                step["actor"].as_str().ok_or("missing original actor")?,
                hub,
            )
            .await;
            if let Err(error) = &paired
                && error.is::<crate::social::Offline>()
            {
                // Main is not held: the turn comes back once its receiver may have reconnected.
                let until = super::now()? + RECONNECT_MS;
                write(store, cfg, Change::Reconnect(exec.to_owned(), until)).await?;
                return Ok(());
            }
            paired?;
            continue;
        }
        let logical = step["logical"].as_str().ok_or("missing logical request")?;
        let task: Option<Task> = serde_json::from_value(step["task"].clone())?;
        if cfg.profile_binding.is_some() && cfg.credentials.is_none() {
            return Err("original_provider_credential_unavailable".into());
        }
        // A request carrying a hop's provider state goes to that hop; any other to the head.
        let entry: Option<i64> =
            sqlx::query_scalar("SELECT continuation FROM model_requests WHERE id=?")
                .bind(logical)
                .fetch_one(store.readers())
                .await?;
        let entry = usize::try_from(entry.unwrap_or(0))?;
        let place = tokio::select! {
            _ = cancel.changed() => return Ok(()),
            place = chain::place() => place,
        };
        let permit = attempt::invoke(
            store,
            Action::Dispatch {
                logical: logical.into(),
                attempt: format!("{logical}:http:{entry}"),
                next: Some(chain::route(cfg, entry)?),
            },
        )
        .await;
        if let Err(error) = &permit
            && error.is::<crate::context::compact_public::job::Withdrawn>()
        {
            continue;
        }
        let permit = permit?;
        if permit["dispatch_now"] != true {
            return Err("original model request already dispatched".into());
        }
        let walked = chain::walk(
            store,
            cfg,
            permit,
            chain::Caller {
                fixed: false,
                finish: chain::finished,
                incomplete: "body_interrupted",
            },
            |hop| {
                attempt::invoke(
                    store,
                    Action::Dispatch {
                        logical: logical.into(),
                        attempt: format!("{logical}:http:{}", hop.key()),
                        next: Some(hop),
                    },
                )
            },
            |hop, raw, _| {
                let mut cancel = cancel.clone();
                let place = &place;
                async move {
                    tokio::select! {
                        _ = cancel.changed() => None,
                        exchange = chain::send_in(place, client, &hop, &raw) => Some(exchange),
                    }
                }
            },
            |hop, body| hop.protocol.usage(body),
        )
        .await;
        // A turn cancelled between two sends is dispatched no more, and that is no failure of its own.
        if walked.is_err() && *cancel.borrow() {
            return Ok(());
        }
        let walked = walked?;
        // The tools an answer asks for may call a model themselves.
        drop(place);
        let chain::Walk::Answer(answer) = walked else {
            continue;
        };
        let chain::Answer {
            attempt: attempt_id,
            cfg: hop,
            request,
            status,
            bytes,
        } = *answer;
        let response = String::from_utf8_lossy(&bytes).to_string();
        let usage = hop.protocol.usage(&response).to_string();
        let parsed = serde_json::from_str::<Value>(&response).unwrap_or(Value::Null);
        let original: Value = serde_json::from_str(&request)?;
        let decoded = hop
            .protocol
            .decode(&response, task.as_ref(), &hop, &original);
        let complete_choice = status == 200 && hop.protocol.complete(&parsed);
        if !complete_choice || decoded.is_err() && task.is_none() {
            attempt::invoke(
                store,
                Action::Hold {
                    attempt: attempt_id,
                    body: response.clone(),
                    usage,
                    diagnostic: if !hop.protocol.is_chat() && response.starts_with("event:") {
                        if hop.protocol.is_messages() {
                            "incomplete_messages_stream"
                        } else if hop.protocol.is_gemini() {
                            "incomplete_generate_content_stream"
                        } else {
                            "incomplete_responses_stream"
                        }
                    } else if step["compact"] == true && complete_choice && !hop.native_web_search {
                        "compact_local_response_invalid"
                    } else {
                        "invalid_or_incomplete_choice"
                    }
                    .into(),
                    partial_bytes: (!hop.protocol.is_chat() && response.starts_with("event:"))
                        .then_some(bytes),
                    unknown: false,
                    status: status.into(),
                },
            )
            .await?;
        } else {
            if step["compact"] == true
                && (decoded.as_ref().is_ok_and(|turn| {
                    turn.intents.as_array().is_none_or(|v| !v.is_empty())
                        || ["native_events", "citations", "media"]
                            .iter()
                            .any(|k| turn.result[*k].as_array().is_some_and(|v| !v.is_empty()))
                        || !turn.result["grounding"].is_null()
                }) || parsed["stop_reason"] == "pause_turn")
            {
                attempt::invoke(
                    store,
                    Action::Hold {
                        attempt: attempt_id,
                        body: response,
                        usage,
                        diagnostic: if step["private_compact"] == true {
                            "private_compact_called_tool_or_paused"
                        } else {
                            "public_compact_called_tool_or_paused"
                        }
                        .into(),
                        partial_bytes: None,
                        unknown: false,
                        status: status.into(),
                    },
                )
                .await?;
                continue;
            }
            let intents = decoded
                .map(|d| d.intents)
                .unwrap_or_else(|_| json!([]))
                .to_string();
            let answered = attempt_id.clone();
            attempt::invoke(
                store,
                Action::Response {
                    attempt: attempt_id,
                    body: response,
                    usage,
                    intents,
                },
            )
            .await?;
            // The watchdog reads this row, so it looks once the answer is stored.
            let replaced: std::result::Result<bool, sqlx::Error> = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM model_attempts a JOIN model_attempts head ON head.logical=a.logical AND head.hop=0
                  WHERE a.id=? AND a.hop>0 AND head.refusal IN('model_unavailable','authentication'))",
            )
            .bind(answered)
            .fetch_one(store.readers())
            .await;
            match replaced {
                Ok(true) => store.active_turns.watchdog.check(),
                Ok(false) => {}
                // The answer is stored and paid for: this only asks for an earlier look.
                Err(_) => eprintln!("Whether a fallback answered could not be read"),
            }
            #[cfg(test)]
            crate::store::tests::commit_barrier("profile-paid-response").await;
            #[cfg(test)]
            if step["compact"] == true {
                crate::store::tests::commit_barrier(if step["private_compact"] == true {
                    "private-response-before-publication"
                } else {
                    "compact-response-before-publication"
                })
                .await;
            }
        }
    }
}
