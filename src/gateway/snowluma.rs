//! SnowLuma deployment commands. Never serialize the environment or client credentials.
use super::dotenv::Document;
use crate::{Result, media::blob::Root};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use serde_json::{Value, json};
use std::{
    env, fs,
    io::Write,
    path::{Path, PathBuf},
};

#[derive(clap::Subcommand)]
pub enum Setup {
    Snowluma {
        #[arg(long)]
        deployment_root: PathBuf,
        #[arg(long, required_unless_present = "disable", conflicts_with = "disable")]
        image: Option<String>,
        #[arg(long)]
        disable: bool,
    },
}

#[derive(clap::Subcommand)]
pub enum Gateway {
    /// Print the OneBot actions that the server itself relies on. Nothing is asked of a gateway.
    Doctor {
        #[arg(long, value_enum)]
        provider: Provider,
    },
}
#[derive(Clone, Copy, clap::ValueEnum)]
pub enum Provider {
    Snowluma,
}

type Declared = (
    &'static str,
    &'static str,
    &'static str,
    &'static [&'static str],
);
/// Each action, what it does, the capability it stands for and what it has to be given.
const ACTIONS: [Declared; 7] = [
    (
        "send_private_msg",
        "send",
        "send_private",
        &["user_id", "message"],
    ),
    (
        "send_group_msg",
        "send",
        "send_group",
        &["group_id", "message"],
    ),
    (
        "get_group_member_info",
        "read",
        "group_member_probe",
        &["group_id", "user_id"],
    ),
    ("get_image", "read", "media_fetch", &["file"]),
    ("get_forward_msg", "read", "forward_read", &["id"]),
    (
        "get_group_msg_history",
        "read",
        "message_history",
        &["group_id", "count"],
    ),
    (
        "get_friend_msg_history",
        "read",
        "message_history",
        &["user_id", "count"],
    ),
];

/// Upstream `gateway/compatibility.py`: what is declared, without a call and without a secret.
pub fn contract(provider: Provider) -> Value {
    let (provider, path) = match provider {
        Provider::Snowluma => ("snowluma", super::qq::SNOWLUMA_PATH),
    };
    let actions = ACTIONS.map(|(action, effect, capability, parameters)| {
        json!({"action":action,"effect":effect,"provider_capability":capability,"required_parameters":parameters})
    });
    json!({"provider_id":provider,"protocol":"onebot_v11","reverse_ws_paths":[path],"core_actions":actions,
        "contract_status":"declared","live_probe":"not_run","provider_private_actions":"not_guaranteed"})
}

fn nonce() -> Result<String> {
    let mut data = [0u8; 32];
    getrandom::fill(&mut data).map_err(|_| "gateway randomness unavailable")?;
    Ok(URL_SAFE_NO_PAD.encode(data))
}

fn save(root: &Root, name: &str, data: &[u8], owner: Option<(u32, u32)>) -> Result<()> {
    exchange(root, name, data, owner, None)
}

/// Write the new file whole beside the old one, then exchange them if the old one still has `expected`.
fn exchange(
    root: &Root,
    name: &str,
    data: &[u8],
    owner: Option<(u32, u32)>,
    expected: Option<&str>,
) -> Result<()> {
    let temp = format!(".{}.tmp", nonce()?);
    let mut file = root.create(&temp)?;
    let result = (|| -> Result<()> {
        file.write_all(data)?;
        #[cfg(unix)]
        if let Some((uid, gid)) = owner {
            std::os::unix::fs::fchown(&file, Some(uid), Some(gid))?;
        }
        #[cfg(not(unix))]
        let _ = owner;
        file.sync_all()?;
        drop(file);
        if let Some(expected) = expected
            && root.snapshot(name)?.digest != expected
        {
            return Err("deployment changed while preparing gateway".into());
        }
        root.replace(&temp, name)
    })();
    if result.is_err() {
        let _ = root.unlink(&temp);
    }
    result
}

fn port(value: &str) -> Result<u16> {
    value
        .trim()
        .parse::<u16>()
        .ok()
        .filter(|p| *p > 0)
        .ok_or_else(|| "invalid SnowLuma port".into())
}

fn numeric(value: &str) -> Result<u32> {
    value
        .trim()
        .parse::<u32>()
        .ok()
        .filter(|v| *v <= i32::MAX as u32)
        .ok_or_else(|| "invalid SnowLuma owner".into())
}

pub fn setup(command: &Setup) -> Result<()> {
    let Setup::Snowluma {
        deployment_root,
        image,
        disable,
    } = command;
    let root = Root::open(deployment_root)?;
    // The lock `yuki setup` takes on the same directory. Without it nothing is changed.
    #[cfg(unix)]
    let _held = {
        let directory = fs::File::open(deployment_root)?;
        directory
            .try_lock()
            .map_err(|_| "deployment changed while preparing gateway")?;
        directory
    };
    let original = root.snapshot(".env")?;
    let text = std::str::from_utf8(&original.data)?;
    let document = Document::new(text);
    let vars = document.values();
    let get = |key| vars.get(key).trim();
    let mut profiles: Vec<&str> = get("COMPOSE_PROFILES")
        .split(',')
        .map(str::trim)
        // The former speech service must not be reactivated by a gateway change.
        .filter(|s| {
            !s.is_empty()
                && !s.eq_ignore_ascii_case("snowluma")
                && !s.eq_ignore_ascii_case("speech")
        })
        .collect();
    let mut updates = Vec::new();
    if *disable {
        if get("SNOWLUMA_VNC_HOST") == "snowluma" {
            updates.push(("SNOWLUMA_VNC_HOST", String::new()));
        }
    } else {
        let image = image.as_deref().ok_or("image required")?;
        if image.is_empty()
            || image.starts_with('-')
            || image.starts_with("replace-with-")
            || !image
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_-./:@".contains(&b))
        {
            return Err("invalid SnowLuma image".into());
        }
        if let Some(value) = vars.given("SNOWLUMA_WEBUI_HOST_PORT") {
            port(value)?;
        }
        for field in ["SNOWLUMA_UID", "SNOWLUMA_GID"] {
            if let Some(value) = vars.given(field) {
                numeric(value)?;
            }
        }
        profiles.push("snowluma");
        updates.push(("SNOWLUMA_IMAGE", image.to_owned()));
        updates.push(("SNOWLUMA_VNC_HOST", "snowluma".to_owned()));
        for key in ["ONEBOT_ACCESS_TOKEN", "SNOWLUMA_VNC_PASSWORD"] {
            let value = get(key);
            if value.is_empty() || value.to_ascii_lowercase().starts_with("replace-with-") {
                updates.push((key, nonce()?));
            } else if key == "SNOWLUMA_VNC_PASSWORD" && value.chars().count() < 8 {
                return Err("SnowLuma password is too short".into());
            }
        }
    }
    updates.push(("COMPOSE_PROFILES", profiles.join(",")));
    // Read back as a whole before the exchange: every value given here, and every other setting as it was.
    let body = document.with(&updates)?;
    #[cfg(unix)]
    let owner = Some(root.deployment_owner(".env")?);
    #[cfg(not(unix))]
    let owner = None;
    exchange(
        &root,
        ".env",
        body.as_bytes(),
        owner,
        Some(&original.digest),
    )
}

fn setting(key: &str) -> Option<String> {
    env::var(key)
        .ok()
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty())
}

pub fn render(path: &Path, bundled: bool) -> Result<()> {
    let token = setting("ONEBOT_ACCESS_TOKEN").ok_or("OneBot access token missing")?;
    let url = setting("SNOWLUMA_REVERSE_WS_URL")
        .unwrap_or_else(|| "ws://bot:8080/onebot/v11/snowluma/ws".to_owned());
    let endpoint = reqwest::Url::parse(&url).map_err(|_| "invalid reverse WS URL")?;
    if !matches!(endpoint.scheme(), "ws" | "wss")
        || endpoint.host_str().is_none()
        || !endpoint.username().is_empty()
        || endpoint.password().is_some()
        || endpoint.fragment().is_some()
    {
        return Err("invalid reverse WS URL".into());
    }
    let interval = setting("SNOWLUMA_ONEBOT_RECONNECT_INTERVAL_MS")
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(5000)
        .max(1000);
    let directory = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let name = path
        .file_name()
        .and_then(|s| s.to_str())
        .ok_or("invalid config name")?;
    let owner = if bundled {
        if name != "onebot.json" || directory.file_name().is_none_or(|s| s != "config") {
            return Err("bundled gateway requires a dedicated config/onebot.json".into());
        }
        Some((
            numeric(&setting("SNOWLUMA_UID").unwrap_or_else(|| "1000".into()))?,
            numeric(&setting("SNOWLUMA_GID").unwrap_or_else(|| "1000".into()))?,
        ))
    } else {
        None
    };
    fs::create_dir_all(directory)?;
    let root = Root::open(directory)?;
    let source = root.snapshot_optional(name)?;
    let mut value: Value = match &source {
        Some(s) => serde_json::from_slice(&s.data).map_err(|_| "invalid SnowLuma config")?,
        None => json!({}),
    };
    let clients = value
        .as_object_mut()
        .ok_or("invalid SnowLuma root")?
        .entry("networks")
        .or_insert_with(|| json!({}))
        .as_object_mut()
        .ok_or("invalid SnowLuma networks")?
        .entry("wsClients")
        .or_insert_with(|| json!([]))
        .as_array_mut()
        .ok_or("invalid SnowLuma clients")?;
    let mut managed = Some(
        json!({"name":"yuki","enabled":true,"url":url,"role":"Universal",
        "accessToken":token,"messageFormat":"array","reportSelfMessage":false,"reconnectIntervalMs":interval}),
    );
    clients.retain_mut(|item| {
        if item["name"] != "yuki" {
            return true;
        }
        if let Some(client) = managed.take() {
            *item = client;
            true
        } else {
            false
        }
    });
    if let Some(client) = managed {
        clients.push(client);
    }
    let mut data = serde_json::to_vec_pretty(&value)?;
    data.push(b'\n');
    if source.map(|s| s.digest) != root.snapshot_optional(name)?.map(|s| s.digest) {
        return Err("SnowLuma settings changed during update".into());
    }
    #[cfg(unix)]
    if let Some((uid, gid)) = owner {
        root.deployment_config_owner(uid, gid)?;
    }
    save(&root, name, &data, owner)
}

/// Upstream 4.2.1's own bytes (src/yuki/deployment_setup/snowluma_runtime.py). They run inside the
/// SnowLuma container and ask this server only for its lifecycle state, over HTTP.
const SCRIPTS: [(&str, &[u8]); 4] = [
    ("entrypoint.sh", include_bytes!("snowluma/entrypoint.sh")),
    (
        "qq_supervise.py",
        include_bytes!("snowluma/qq_supervise.py"),
    ),
    ("healthcheck.py", include_bytes!("snowluma/healthcheck.py")),
    (
        "lifecycle_watchdog.py",
        include_bytes!("snowluma/lifecycle_watchdog.py"),
    ),
];

/// Each script is replaced whole: a container that starts meanwhile reads the old or the new one.
pub fn write_scripts(directory: &Path) -> Result<()> {
    fs::create_dir_all(directory)?;
    executable(directory)?;
    for (name, content) in SCRIPTS {
        let staged = directory.join(format!(".{name}.{}.tmp", nonce()?));
        let result = fs::write(&staged, content)
            .and_then(|()| executable(&staged))
            .and_then(|()| fs::rename(&staged, directory.join(name)));
        if let Err(error) = result {
            let _ = fs::remove_file(&staged);
            return Err(error.into());
        }
    }
    Ok(())
}

/// Mode 0755, whatever the umask is: the SnowLuma container reads these as another user.
fn executable(path: &Path) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(0o755))?;
    }
    #[cfg(not(unix))]
    let _ = path;
    Ok(())
}

pub fn start() -> Result<()> {
    if setting("COMPOSE_PROFILES").is_some_and(|s| s.split(',').any(|p| p.trim() == "snowluma"))
        && let Some(output) = setting("SNOWLUMA_CONFIG_OUTPUT")
    {
        render(Path::new(&output), true)?;
    }
    Ok(())
}

pub fn runtime() -> Result<Value> {
    let data = PathBuf::from(setting("SNOWLUMA_DATA").unwrap_or_else(|| "/app/data".into()));
    let exe = setting("SNOWLUMA_REAL_QQ_BIN")
        .into_iter()
        .chain(["/opt/QQ/qq".into(), "/usr/bin/qq".into()])
        .find(|p| {
            if !Path::new(p).is_file() {
                return false;
            }
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                fs::metadata(p).is_ok_and(|m| m.permissions().mode() & 0o111 != 0)
            }
            #[cfg(not(unix))]
            {
                true
            }
        });
    let hook = setting("SNOWLUMA_HOOK_RUNTIME_DIR")
        .or_else(|| setting("XDG_RUNTIME_DIR"))
        .unwrap_or_else(|| {
            format!(
                "/tmp/runtime-{}",
                setting("SNOWLUMA_UID").unwrap_or_else(|| "1000".into())
            )
        });
    let web = port(&setting("SNOWLUMA_WEBUI_PORT").unwrap_or_else(|| "5099".into()))?;
    let mapped = port(&setting("SNOWLUMA_WEBUI_HOST_PORT").unwrap_or_else(|| "5099".into()))?;
    let host = setting("SNOWLUMA_VNC_HOST");
    let vnc = if host.is_some() {
        Some(port(
            &setting("SNOWLUMA_VNC_PORT").unwrap_or_else(|| "5900".into()),
        )?)
    } else {
        None
    };
    Ok(
        json!({"config_present":data.join("config/onebot.json").is_file(),"data":data,"qq":exe,"hook_runtime":hook,
              "webui_container_port":web,"webui_host_port":mapped,"vnc_host":host,"vnc_port":vnc}),
    )
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    #[test]
    fn the_environment_file_is_changed_only_under_the_lock_and_only_as_it_was_read() {
        let folder = env::temp_dir().join(format!("yuki-gateway-env-{}", std::process::id()));
        fs::create_dir(&folder).unwrap();
        let file = folder.join(".env");
        fs::write(&file, "COMPOSE_PROFILES=snowluma\n").unwrap();
        let disable = Setup::Snowluma {
            deployment_root: folder.clone(),
            image: None,
            disable: true,
        };
        let held = fs::File::open(&folder).unwrap();
        held.try_lock().unwrap();
        assert!(setup(&disable).is_err());
        let read = || fs::read_to_string(&file).unwrap();
        assert_eq!(read(), "COMPOSE_PROFILES=snowluma\n");
        drop(held);

        fs::write(
            &file,
            "COMPOSE_PROFILES=Speech,monitoring,snowluma,speech-tools\n",
        )
        .unwrap();
        setup(&disable).unwrap();
        assert_eq!(
            Document::new(&read()).values().get("COMPOSE_PROFILES"),
            "monitoring,speech-tools"
        );

        // Quotes, comments and values over several lines are what python-dotenv takes them for.
        let written = "NOTE=\"first\nCOMPOSE_PROFILES=inside\n\" # why\nCOMPOSE_PROFILES=\"other, SPEECH\" # note\nONEBOT_ACCESS_TOKEN=\"\" # none\n";
        fs::write(&file, written).unwrap();
        let enable = Setup::Snowluma {
            deployment_root: folder.clone(),
            image: Some("repo/x:1".into()),
            disable: false,
        };
        setup(&enable).unwrap();
        let values = Document::new(&read()).values();
        assert_eq!(values.get("COMPOSE_PROFILES"), "other,snowluma");
        assert!(values.get("ONEBOT_ACCESS_TOKEN").len() > 20);
        assert_eq!(values.get("NOTE"), "first\nCOMPOSE_PROFILES=inside\n");
        assert!(
            read()
                .starts_with("NOTE=\"first\nCOMPOSE_PROFILES=inside\n\" # why\nCOMPOSE_PROFILES=")
        );

        // Compose reads its own spelling. Another one is another setting.
        fs::write(&file, "compose_profiles=mine\n").unwrap();
        setup(&enable).unwrap();
        assert!(read().starts_with("compose_profiles=mine\n"));
        let values = Document::new(&read()).values();
        assert_eq!(values.get("COMPOSE_PROFILES"), "snowluma");
        // An open quote is found before anything is written.
        let open = "COMPOSE_PROFILES=other\nNOTE=\"first\n";
        fs::write(&file, open).unwrap();
        let refused = setup(&enable).unwrap_err().to_string();
        assert_eq!(refused, ".env has a quote that is not closed");
        assert_eq!(read(), open);

        let root = Root::open(&folder).unwrap();
        let before = root.snapshot(".env").unwrap().digest;
        fs::write(&file, "THEIRS=1\n").unwrap();
        assert!(exchange(&root, ".env", b"OURS=1\n", None, Some(&before)).is_err());
        assert_eq!(read(), "THEIRS=1\n");
        assert_eq!(fs::read_dir(&folder).unwrap().count(), 1);
        fs::remove_dir_all(&folder).unwrap();
    }
}
