mod commands;
mod config;
mod context;
mod cutover;
mod gateway;
mod handoff;
mod history;
mod host;
mod https;
mod identity;
mod ingress;
mod media;
mod memory;
mod model;
mod operator;
mod privacy;
mod runtime;
mod settings;
mod skills;
mod social;
mod store;
mod tools;
mod upgrade;
mod work;

use axum::{Json, Router, extract::State, http::StatusCode, routing::get};
use clap::{CommandFactory, Parser, Subcommand};
use serde_json::{Value, json};
use std::ffi::OsString;
use std::io::Read;
use std::path::PathBuf;
use std::sync::Arc;
use tokio::sync::Notify;

type Error = Box<dyn std::error::Error + Send + Sync>;
type Result<T> = std::result::Result<T, Error>;

/// A reason written for the person who runs the command. It quotes no file, no setting's value and
/// no other program's words, so a caller may show it.
#[derive(Debug)]
struct Refused(String);
impl std::fmt::Display for Refused {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(&self.0)
    }
}
impl std::error::Error for Refused {}

pub(crate) fn refused(reason: impl Into<String>) -> Error {
    Box::new(Refused(reason.into()))
}

/// What may be shown of any error: a reason of ours, the system's own words for its error number, or
/// a fixed code. Everything else may quote what somebody typed.
pub(crate) fn said(error: &(dyn std::error::Error + Send + Sync + 'static)) -> String {
    if let Some(Refused(reason)) = error.downcast_ref() {
        return reason.clone();
    }
    if let Some(number) = error
        .downcast_ref::<std::io::Error>()
        .and_then(std::io::Error::raw_os_error)
    {
        return std::io::Error::from_raw_os_error(number).to_string();
    }
    #[cfg(unix)]
    if let Some(number) = error.downcast_ref::<rustix::io::Errno>() {
        return std::io::Error::from(*number).to_string();
    }
    let text = error.to_string();
    let code = (1..=64).contains(&text.len())
        && text.contains('_')
        && text
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_');
    if code { text } else { "internal_error".into() }
}

/// The version this server reports. A release build is given its own in YUKI_RELEASE_VERSION; any
/// other build reports the crate's development version, which no deployment check accepts.
const VERSION: &str = reported(option_env!("YUKI_RELEASE_VERSION"));
const fn reported(release: Option<&'static str>) -> &'static str {
    match release {
        Some(version) if !version.is_empty() => version,
        _ => env!("CARGO_PKG_VERSION"),
    }
}

#[derive(Parser)]
#[command(version, about = "Yuki Rust core")]
struct Args {
    #[arg(long, global = true)]
    data: Option<PathBuf>,
    /// Use the witnessed plugin wire 1.0 for a new installation or its existing volume.
    #[arg(long, global = true)]
    plugin_base_1: bool,
    #[command(subcommand)]
    command: Action,
}
#[derive(Subcommand)]
enum Action {
    /// Describe the compiled stable plugin surface without opening a data directory.
    PluginSurface,
    /// Print every command and argument this build accepts, for the programs that call it.
    CommandTree,
    /// Update the bundled gateway profile in a deployment's private environment.
    Setup {
        #[command(subcommand)]
        command: gateway::snowluma::Setup,
    },
    /// Merge one managed reverse WebSocket client with existing settings.
    RenderSnowlumaConfig {
        #[arg(long)]
        output: PathBuf,
    },
    /// Write the scripts the SnowLuma container runs into the volume it shares with this server.
    RenderSnowlumaRuntime {
        #[arg(long)]
        output: PathBuf,
    },
    /// Describe what this server asks of a QQ gateway.
    Gateway {
        #[command(subcommand)]
        command: gateway::snowluma::Gateway,
    },
    /// Resolve gateway paths and ports without opening an external session.
    SnowlumaRuntime,
    Init {
        #[arg(long, value_enum, default_value = "hybrid")]
        memory_mode: memory::embedding::Mode,
    },
    Migrate {
        /// Name the character of a deployment that has none yet. An existing one keeps its name.
        #[arg(long)]
        character_name: Option<String>,
    },
    ImportModels(model::profile_store::legacy::Options),
    /// Read a stopped snapshot into the owner’s non-executable history database.
    ImportHistory(handoff::Options),
    /// Prepare, activate or retire a fenced, stopped-source handoff.
    Cutover {
        #[command(subcommand)]
        command: cutover::Command,
    },
    /// Read v4 Work data by the revision it was written under, without writing it.
    InspectWork {
        #[arg(long)]
        source: std::path::PathBuf,
    },
    /// Take over the directory of a stopped Python Yuki 4.2.x. Its database and files stay as they are.
    Upgrade(upgrade::Options),
    /// Ask one model once whether it answers. The connection is one JSON object on standard input.
    CheckModel,
    /// Check a deployment that is not in use yet: all that a start would read, and that its Agent model is
    /// the connection given as one JSON object on standard input. Names the file and field in the way.
    CheckInstall,
    /// Send one HTTPS request, given as one JSON object on standard input.
    HttpsRequest,
    /// Approve, enable and disable the plugins of a stopped Host as one JSON object on standard input decides.
    /// Answers `running` and changes nothing while the Host runs.
    ApplyPlugins,
    Doctor,
    Run,
    Operator {
        #[command(subcommand)]
        command: operator::Action,
    },
}

/// One command as clap parses it. A flag has no "value"; whatever is absent is false or none.
fn command_tree(command: &clap::Command) -> Value {
    let mut tree = json!({});
    for arg in command.get_arguments() {
        let mut shape = json!({});
        if arg.is_required_set() {
            shape["required"] = json!(true);
        }
        if arg.get_action().takes_values() {
            shape["value"] = json!(true);
            let choices = arg.get_possible_values();
            if !choices.is_empty() {
                shape["choices"] = choices.iter().map(|c| json!(c.get_name())).collect();
            }
        }
        if let Some(long) = arg.get_long() {
            tree["options"][format!("--{long}")] = shape;
        } else {
            shape["name"] = json!(arg.get_id().as_str());
            match &mut tree["arguments"] {
                Value::Array(listed) => listed.push(shape),
                none => *none = json!([shape]),
            }
        }
    }
    for next in command.get_subcommands() {
        tree["commands"][next.get_name()] = command_tree(next);
    }
    tree
}

async fn ready(State(store): State<store::Store>) -> (StatusCode, Json<serde_json::Value>) {
    let health = store.health().await;
    let ready = health.reader_ok && health.writer_accepting;
    (
        if ready {
            StatusCode::OK
        } else {
            StatusCode::SERVICE_UNAVAILABLE
        },
        Json(json!({"ready":ready})),
    )
}
async fn health(State(store): State<store::Store>) -> std::result::Result<Json<Value>, StatusCode> {
    let database = store.health().await;
    let mut health = json!(database);
    health["version"] = json!(VERSION);
    let available = database.reader_ok && database.writer_accepting;
    health["database"] = json!(if available { "ok" } else { "unavailable" });
    health["database_read"] = json!(if database.reader_ok {
        "ok"
    } else {
        "unavailable"
    });
    health["database_writer"] = json!(if database.writer_accepting {
        "accepting"
    } else {
        "stopped"
    });
    // Only runtime signals belong on the public path. Vector coverage and usage
    // remain available through the authenticated operator's vector-status command.
    let vectors = store.vectors.is_some();
    let worker = |name| {
        store
            .control
            .as_ref()
            .map_or((false, false), |service| service.worker_state(name))
    };
    let (work, work_running) = worker("work");
    let (automation, automation_running) = worker("automation");
    let (_, vector_running) = worker("memory_vectors");
    health["runtime_work"] = store.active_turns.runtime_status(work, work_running);
    health["watchdog"] = store.active_turns.watchdog.status();
    health["plugin_system_enabled"] = json!(settings::get().plugins.on());
    health["llm_configured"] = json!(model::profile_store::runtime::configured(&store).await);
    health["web_configured"] = json!(
        store
            .main
            .as_ref()
            .is_some_and(|cfg| cfg.native_web_search || cfg.gemini_mixed_tools)
    );
    health["vision_configured"] = json!(store.main.as_ref().is_some_and(|cfg| cfg.vision_input));
    health["automation_enabled"] = json!(automation);
    health["automation_worker_running"] = json!(automation_running);
    health["memory_embedding_enabled"] = json!(vectors);
    health["memory_embedding_configured"] = json!(vectors);
    health["memory"] = json!({
        "mode":if vectors { "hybrid" } else { "lexical-only" },
        "degraded":vectors && settings::get().embedding.worker && !vector_running
    });
    let maintenance = if database.reader_ok {
        host::maintenance_state(&store).await.unwrap_or(Value::Null)
    } else {
        Value::Null
    };
    health["memory_self_reflection"] = maintenance["reflection"].clone();
    health["memory_maintenance_running"] = maintenance["running"].clone();
    health["memory_maintenance_last_success_at"] = maintenance["last_success_at"].clone();
    health["plugin_running_count"] = maintenance["plugin_count"].clone();
    // A failed read of who is registered fails the answer, as upstream's does; a store that cannot be read at all has
    // been told above.
    let platforms = if database.reader_ok {
        gateway::health::platforms(&store)
            .await
            .map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?
    } else {
        Default::default()
    };
    health["onebot_connected"] = json!(
        platforms
            .get("qq")
            .is_some_and(|qq| qq.connected && qq.summary()["healthy"] != false)
    );
    health["telegram_gateway"] = platforms
        .get("telegram")
        .filter(|telegram| telegram.owner.is_some())
        .map_or_else(
            || json!({"enabled":false,"running":false,"healthy":null}),
            |telegram| telegram.summary(),
        );
    health["gateways"] = platforms
        .iter()
        .map(|(name, platform)| (name.clone(), platform.summary()))
        .collect::<serde_json::Map<_, _>>()
        .into();
    if store
        .profile_files
        .as_ref()
        .is_some_and(|service| service.connections_suspended())
    {
        health["memory"]["degraded"] = json!(true);
        health["memory"]["reason"] = json!("original_configuration_pending_restart");
    }
    let degraded = !available
        || (work && !work_running)
        || (automation && !automation_running)
        || health["memory"]["degraded"] == true
        || health["memory_self_reflection"].is_null()
        || platforms.values().any(|platform| platform.failing());
    health["status"] = json!(if degraded { "degraded" } else { "ok" });
    Ok(Json(health))
}

async fn close_writer(store: &store::Store) {
    if let Err(error) = store.shutdown().await {
        eprintln!(
            "{}",
            json!({"error":"writer_close_unknown","detail":error.to_string()})
        );
        std::process::exit(1); // Keep owner held until the OS terminates all process handles.
    }
}

async fn execute(args: Args) -> Result<()> {
    if matches!(args.command, Action::CommandTree) {
        println!("{}", command_tree(&Args::command()));
        return Ok(());
    }
    if matches!(args.command, Action::PluginSurface) {
        println!("{}", host::grants::profile_description());
        return Ok(());
    }
    if let Action::InspectWork { source } = &args.command {
        println!("{}", work::legacy::inspect(source).await?);
        return Ok(());
    }
    match &args.command {
        Action::Setup { command } => return gateway::snowluma::setup(command),
        Action::RenderSnowlumaConfig { output } => return gateway::snowluma::render(output, false),
        Action::RenderSnowlumaRuntime { output } => {
            return gateway::snowluma::write_scripts(output);
        }
        Action::Gateway {
            command: gateway::snowluma::Gateway::Doctor { provider },
        } => {
            println!("{}", gateway::snowluma::contract(*provider));
            return Ok(());
        }
        Action::SnowlumaRuntime => {
            println!("{}", gateway::snowluma::runtime()?);
            return Ok(());
        }
        Action::CheckModel => {
            let report = model::profile_store::deployment::check(&https::input()?).await;
            println!("{report}");
            return Ok(());
        }
        Action::HttpsRequest => {
            println!("{}", https::send(&https::input()?).await?);
            return Ok(());
        }
        Action::CheckInstall => {
            let data = args.data.as_deref().ok_or("--data is required")?;
            let report = model::profile_store::deployment::examine(data, &https::input()?);
            println!("{report}");
            return Ok(());
        }
        _ => {}
    }
    let data = args.data.ok_or("--data is required")?;
    let marked = data.join("plugin-base-1.0").try_exists()?;
    let stable = host::grants::selected_build()
        || args.plugin_base_1
        || std::env::current_exe()?.file_stem() == Some(std::ffi::OsStr::new("yuki-base"));
    if stable && !marked && !matches!(args.command, Action::Init { .. }) {
        return Err("stable plugin base requires its own initialized data directory".into());
    }
    host::grants::select_base(stable || marked)?;
    if matches!(
        args.command,
        Action::Run
            | Action::Doctor
            | Action::ApplyPlugins
            | Action::Migrate { .. }
            | Action::Cutover { .. }
            | Action::ImportModels(_)
    ) {
        settings::load()?;
        if matches!(
            args.command,
            Action::Run | Action::Doctor | Action::ApplyPlugins
        ) {
            for notice in settings::stored::start(&data).await? {
                eprintln!("{}", json!({"notice":notice}));
            }
        }
    }
    match args.command {
        Action::PluginSurface
        | Action::CommandTree
        | Action::Setup { .. }
        | Action::RenderSnowlumaConfig { .. }
        | Action::RenderSnowlumaRuntime { .. }
        | Action::Gateway { .. }
        | Action::SnowlumaRuntime
        | Action::CheckModel
        | Action::CheckInstall
        | Action::HttpsRequest => unreachable!("handled before acquiring data"),
        Action::Init { memory_mode } => {
            let owner = config::init(&data, memory_mode)?;
            let version = store::bootstrap(&owner.data).await?;
            println!(
                "{}",
                json!({"status":"initialized","schema_version":version})
            );
        }
        Action::InspectWork { .. } => unreachable!("inspect-work runs before the data directory"),
        Action::Cutover { command } => println!("{}", cutover::run(&data, command).await?),
        Action::Upgrade(options) => {
            let report = upgrade::run(&data, options).await;
            println!("{}", report.map_err(|error| refused(said(&*error)))?);
        }
        Action::ImportHistory(options) => println!("{}", handoff::run(&data, options).await?),
        Action::ImportModels(options) => {
            let result = model::profile_store::legacy::run(&data, options).await?;
            println!("{}", result);
            if result["ok"] != true {
                std::process::exit(1);
            }
        }
        Action::Migrate { character_name } => {
            config::Config::read(&data)?;
            let owner = config::Owner::acquire(&data)?;
            let version = store::bootstrap(&owner.data).await?;
            let mut report = json!({"status":"migrated","schema_version":version});
            // A name the character had before an upgrade outranks the installer's.
            let given = settings::get().app.character_name.clone();
            if let Some(name) = upgrade::character(&owner.data)?
                .or(character_name)
                .or(given)
            {
                report["character"] = store::name_character(&owner.data, &name).await?;
            }
            println!("{report}");
        }
        Action::ApplyPlugins => {
            let body: Value = serde_json::from_str(&https::input()?)
                .map_err(|_| refused("the plugin decisions cannot be read"))?;
            if config::Owner::vacant(&data)?.is_none() {
                println!("{}", json!({"running":true}));
                return Ok(());
            }
            let owner = config::Owner::acquire(&data)?;
            let declared = config::Config::declared_plugins(&owner.data)?;
            let config = config::Config::read(&owner.data)?;
            let mut installs = config.plugins;
            installs.extend(config.plugins_off);
            store::bootstrap(&owner.data).await?;
            println!(
                "{}",
                store::decide_plugins(&owner.data, &installs, &declared, &body).await?
            );
        }
        Action::Doctor => {
            let config = config::Config::read(&data)?;
            let mut report = json!({"configured":true,"format_version":config.format_version,
                "database_present":data.join("core.sqlite").is_file(),
                "external_probes":false,"mutation_attempted":false});
            let notices = settings::get().notices(&config, &data);
            if !notices.is_empty() {
                report["notices"] = json!(notices);
            }
            println!("{report}");
        }
        Action::Operator { command } => operator::invoke(&data, command).await?,
        Action::Run => {
            let mut config = config::Config::read(&data)?;
            let owner = config::Owner::acquire(&data)?;
            for notice in settings::get().notices(&config, &owner.data) {
                eprintln!("{}", json!({"notice":notice}));
            }
            gateway::snowluma::start()?;
            #[cfg(unix)]
            let mut terminate =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
            let listener = tokio::net::TcpListener::bind(config.listen).await?;
            let mut store = store::Store::open(&owner).await?;
            model::profile_store::clear(&owner.data, config.model_profiles_file.as_deref()).await?;
            store.main = config.main.clone().map(Arc::new);
            store.command_secrets = Some(
                privacy::secrets::location(&owner.data, config.model_profiles_file.as_deref())?
                    .into(),
            );
            store.data = Some(owner.data.as_path().into());
            let named = [&config.written_profiles_file, &config.model_profiles_file];
            privacy::secrets::find(&store, named.map(|file| file.as_deref())).await?;
            store.reflection_budget = config.reflection_budget.take();
            store.control = Some(operator::domain::Service::open(
                &owner.data,
                config.operator_registry_file.as_deref(),
                config
                    .main
                    .as_ref()
                    .map(|c| c.name.as_str())
                    .unwrap_or("Yuki"),
                &config.bot_aliases,
            )?);
            operator::domain::invoke(&store, operator::domain::Request::Start).await?;
            if let Some(path) = &config.model_profiles_file {
                let baseline = store
                    .main
                    .as_deref()
                    .cloned()
                    .ok_or("model profiles require Main runtime policy")?;
                store.profile_files = Some(model::profile_store::Service::open(
                    &owner.data,
                    path,
                    config.operator_registry_file.as_deref(),
                    baseline.clone(),
                )?);
                model::profile_store::recover(&store, &owner.data).await?;
                store.profile_files = Some(model::profile_store::Service::open(
                    &owner.data,
                    path,
                    config.operator_registry_file.as_deref(),
                    baseline,
                )?);
                let pending: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM core_meta WHERE key='model-profile-active-operation')")
                    .fetch_one(store.readers()).await?;
                Arc::get_mut(
                    store
                        .profile_files
                        .as_mut()
                        .ok_or("profile_service_unavailable")?,
                )
                .ok_or("profile_service_already_shared")?
                .configure_connections(&mut config, pending)?;
                model::profile_store::invoke(&store, model::profile_store::Request::Start).await?;
                store.main = model::profile_store::runtime::current(&store).await?;
            }
            store.media = Some(media::Runtime::open(&owner.data, config.media)?);
            media::recover(&store).await?;
            let vectors = memory::embedding::start(&mut store, config.memory).await?;
            settings::stored::vectors(store.vectors.is_some());
            let extraction = memory::extract::start(store.clone(), config.extraction).await?;
            store.search = model::search::start(config.search)?;
            store
                .write(store::Mutation::TraceRetention(
                    settings::get().logging.trace_days,
                ))
                .await?;
            let qq = gateway::qq::Hub::new(store.clone(), config.qq, &owner.data).await?;
            let off = config.plugins_off.into_iter().map(|p| p.id).collect();
            host::Hub::start(&mut store, config.plugins, off, &owner.data, qq.clone()).await?;
            let stop = Arc::new(Notify::new());
            let control = match operator::listen(
                &owner.data,
                store.clone(),
                stop.clone(),
                qq.clone(),
            )
            .await
            {
                Ok(control) => control,
                Err(error) => {
                    close_writer(&store).await;
                    return Err(error);
                }
            };
            println!(
                "{}",
                json!({"status":"ready","listen":listener.local_addr()?.to_string(),
                "operator":operator::endpoint(&owner.data)})
            );
            let router = Router::new()
                .route(
                    "/livez",
                    get(|| async { Json(json!({"live":true,"status":"alive"})) }),
                )
                .route("/readyz", get(ready))
                .route("/healthz", get(health))
                .with_state(store.clone())
                .merge(qq.router())
                .merge(host::personal::router(store.clone()))
                .merge(model::profile_store::http::router(store.clone()));
            let router = router.merge(operator::domain::http::router(store.clone()));
            let media = media::start(store.clone());
            let memory = memory::start(store.clone(), qq.clone());
            let commands = commands::start(store.clone());
            let runner = runtime::main::start(store.clone(), owner.data.clone(), qq.clone())?;
            let watchdog = runtime::main::watchdog::start(store.clone(), qq.clone());
            let history = history::start(store.clone());
            let secrets = privacy::secrets::start(store.clone());
            let exits = host::terminal_exits::start(store.clone());
            if let Some(domain) = &store.control {
                for name in ["work", "automation", "subagents"] {
                    let on = name != "automation" || settings::get().automation.enabled;
                    domain.worker(name, on && store.main.is_some(), runner.as_ref());
                }
                domain.worker("watchdog", watchdog.is_some(), watchdog.as_ref());
                domain.worker("history", true, Some(&history));
                domain.worker("media", true, Some(&media));
                domain.worker("memory_delivery", true, Some(&memory));
                domain.worker("chat_commands", true, Some(&commands));
                domain.worker(
                    "memory_extraction",
                    extraction.is_some(),
                    extraction.as_ref(),
                );
                domain.worker("memory_vectors", vectors.is_some(), vectors.as_ref());
            }
            let signal = stop.clone();
            let draining = store.draining_http.clone();
            let service = axum::serve(listener, router).with_graceful_shutdown(async move {
                #[cfg(unix)]
                tokio::select! { _ = signal.notified() => {}, _ = tokio::signal::ctrl_c() => {}, _ = terminate.recv() => {} }
                #[cfg(windows)]
                tokio::select! { _ = signal.notified() => {}, _ = tokio::signal::ctrl_c() => {} }
                draining.send_replace(true);
                qq.shutdown();
            }).await;
            if let Some(host) = &store.host {
                host.stop().await;
            }
            if let Some(worker) = vectors {
                worker.abort();
                let _ = worker.await;
            }
            media.abort();
            let _ = media.await;
            if let Some(worker) = extraction {
                worker.abort();
                let _ = worker.await;
            }
            commands.abort();
            let _ = commands.await;
            memory.abort();
            let _ = memory.await;
            history.abort();
            let _ = history.await;
            secrets.abort();
            let _ = secrets.await;
            exits.abort();
            let _ = exits.await;
            if let Some(watchdog) = watchdog {
                watchdog.abort();
                let _ = watchdog.await;
            }
            if let Some(runner) = runner {
                runner.abort();
                let _ = runner.await;
                runtime::main::cut(&store).await;
            }
            control.abort();
            let _ = control.await;
            close_writer(&store).await;
            service?;
            drop(owner);
        }
    }
    Ok(())
}

const ARGUMENTS_STDIN: &str = "--arguments-stdin";

/// A last argument of --arguments-stdin takes the rest from standard input, as one JSON array of
/// strings. Another program passes private text this way: arguments show in the process list, and
/// one is limited to 128 KiB on Linux.
fn arguments(mut given: Vec<OsString>, input: impl Read) -> Result<Args> {
    if given.len() < 2 || given.last().is_none_or(|last| last != ARGUMENTS_STDIN) {
        return Ok(Args::parse_from(given));
    }
    given.pop();
    let mut raw = String::new();
    input.take(MAX_ARGUMENTS + 1).read_to_string(&mut raw)?;
    if raw.len() as u64 > MAX_ARGUMENTS {
        return Err("arguments on standard input are too long".into());
    }
    // The error is not passed on: it could quote the private text.
    let rest: Vec<String> = serde_json::from_str(&raw)
        .map_err(|_| "standard input must be one JSON array of strings")?;
    given.extend(rest.into_iter().map(OsString::from));
    // Nor is this one: only its kind is a fixed word.
    Args::try_parse_from(given)
        .map_err(|error| format!("invalid arguments on standard input: {:?}", error.kind()).into())
}
const MAX_ARGUMENTS: u64 = 16 * 1024 * 1024;

#[tokio::main]
async fn main() {
    let result = match arguments(std::env::args_os().collect(), std::io::stdin()) {
        Ok(args) => execute(args).await,
        Err(error) => Err(error),
    };
    if let Err(error) = result {
        let mut report = json!({"error":error.to_string()});
        if error.is::<Refused>() {
            report["public"] = json!(true);
        }
        eprintln!("{report}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn given(items: &[&str], input: &str) -> Result<Args> {
        arguments(items.iter().map(OsString::from).collect(), input.as_bytes())
    }

    #[test]
    fn an_error_shown_to_a_person_quotes_nobody() {
        let quoting: Error = serde_json::from_str::<u8>("\"private-word\"")
            .unwrap_err()
            .into();
        assert_eq!(said(&*quoting), "internal_error");
        assert_eq!(said(&*Error::from("private-word")), "internal_error");
        assert_eq!(said(&*Error::from("validation_error")), "validation_error");
        assert_eq!(said(&*refused("persons 2")), "persons 2");
        let system: Error = std::io::Error::from_raw_os_error(13).into();
        assert_eq!(said(&*system), system.to_string());
        let wrapped: Error = std::io::Error::other("private-word").into();
        assert_eq!(said(&*wrapped), "internal_error");
    }

    #[test]
    fn only_a_stamped_build_reports_a_release_version() {
        assert_eq!(reported(Some("4.2.1")), "4.2.1");
        for unstamped in [None, Some("")] {
            assert_eq!(reported(unstamped), env!("CARGO_PKG_VERSION"));
        }
    }

    #[test]
    fn the_command_tree_is_what_the_parser_accepts() {
        let tree = command_tree(&Args::command());
        assert_eq!(tree["options"]["--data"], json!({"value":true}));
        assert_eq!(tree["options"]["--plugin-base-1"], json!({}));
        let operator = &tree["commands"]["operator"]["commands"];
        assert!(operator["resident"].is_null());
        let resident = &operator["memory"]["commands"]["resident"]["commands"];
        assert_eq!(
            resident["set"]["options"],
            json!({"--space":{"value":true},"--self":{},"--facts":{"required":true,"value":true}})
        );
        assert_eq!(
            operator["person"]["commands"]["set-admin"]["arguments"],
            json!([{"name":"id","required":true,"value":true},
                {"name":"admin","required":true,"value":true,"choices":["true","false"]}])
        );
    }

    #[test]
    fn private_arguments_come_from_standard_input_only_when_asked() {
        let read = given(
            &["yuki-core", ARGUMENTS_STDIN],
            r#"["--data","悄悄话","migrate"]"#,
        );
        assert_eq!(read.unwrap().data, Some(PathBuf::from("悄悄话")));
        // Without the flag standard input is left alone.
        given(&["yuki-core", "--data", "here", "migrate"], "not json").unwrap();
        for bad in [
            "",
            "{}",
            "[1]",
            r#"["悄悄话""#,
            r#"["悄悄话"]"#,
            r#"["--data","here","init","--memory-mode","悄悄话"]"#,
        ] {
            let Err(error) = given(&["yuki-core", ARGUMENTS_STDIN], bad) else {
                panic!("accepted {bad}")
            };
            assert!(!error.to_string().contains("悄悄话"));
        }
    }
}
