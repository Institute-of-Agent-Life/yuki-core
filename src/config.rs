use crate::Result;
use serde::{Deserialize, Serialize};
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub format_version: u32,
    #[serde(default)]
    pub model_profiles_file: Option<PathBuf>,
    /// The one the file itself names, whatever the environment put in its place.
    #[serde(skip)]
    pub(crate) written_profiles_file: Option<PathBuf>,
    #[serde(default)]
    pub operator_registry_file: Option<PathBuf>,
    #[serde(default)]
    pub bot_aliases: Vec<String>,
    pub listen: std::net::SocketAddr,
    #[serde(default)]
    pub plugins: Vec<crate::host::Install>,
    /// What PLUGIN_SYSTEM_ENABLED leaves out of `plugins`.
    #[serde(skip)]
    pub(crate) plugins_off: Vec<crate::host::Install>,
    #[serde(default)]
    pub main: Option<crate::runtime::main::Config>,
    #[serde(default)]
    pub memory: crate::memory::embedding::Config,
    /// Retired with the segment limit: an old file's table is read and ignored.
    #[serde(default, rename = "work_segments", skip_serializing)]
    _work_segments: Option<serde::de::IgnoredAny>,
    #[serde(default)]
    pub extraction: Option<crate::memory::extract::Config>,
    #[serde(default)]
    pub(crate) reflection_budget: Option<crate::host::maintenance::ReflectionBudget>,
    #[serde(default)]
    pub search: Option<crate::model::search::Config>,
    #[serde(default)]
    pub qq: Option<crate::gateway::qq::Config>,
    #[serde(default)]
    pub media: crate::media::Config,
}

impl Config {
    /// The file as it is written, before any variable replaces a part of it.
    pub(crate) fn parse(text: &str) -> Result<Self> {
        // The parser's own message quotes the line, which may hold a credential.
        toml::from_str(text).map_err(|error| {
            let before = error.span().and_then(|span| text.get(..span.start));
            let line = before.map_or(1, |before| before.matches('\n').count() + 1);
            crate::refused(format!("yuki.toml cannot be read: see line {line}"))
        })
    }
    /// The `[[plugins]]` tables as they are written.
    pub(crate) fn declared_plugins(data: &Path) -> Result<Vec<serde_json::Value>> {
        let unreadable = || crate::refused("the plugins of yuki.toml cannot be read");
        let text = fs::read_to_string(data.join("yuki.toml"))?;
        let file: toml::Table = toml::from_str(&text).map_err(|_| unreadable())?;
        let declared = file.get("plugins").and_then(toml::Value::as_array);
        let tables = declared.into_iter().flatten().map(serde_json::to_value);
        tables
            .collect::<std::result::Result<_, _>>()
            .map_err(|_| unreadable())
    }
    pub fn read(data: &Path) -> Result<Self> {
        if data.join("plugin-base-1.0").try_exists()? != crate::host::grants::stable_base() {
            return Err("plugin base changed while opening the data directory".into());
        }
        let text = fs::read_to_string(data.join("yuki.toml"))?;
        let mut config = Self::parse(&text)?;
        if config.format_version != 1 {
            return Err("unsupported configuration format".into());
        }
        config
            .written_profiles_file
            .clone_from(&config.model_profiles_file);
        crate::settings::stored::of_start()?.apply(&mut config, data)?;
        if crate::host::grants::stable_base() {
            let methods = crate::host::grants::methods()["methods"]
                .as_object()
                .unwrap();
            config.plugins.retain(|install| {
                let supported = install
                    .grants
                    .iter()
                    .all(|g| methods.values().any(|m| m["grant"] == *g));
                if !supported {
                    eprintln!(
                        "plugin {} requires an unsupported base-1.0 grant",
                        install.id
                    );
                }
                supported
            });
        }
        config.memory.validate()?;
        if let Some(search) = &config.search {
            search.validate()?;
            if search.bridge()
                && search.connection.is_none()
                && config.model_profiles_file.is_none()
            {
                return Err("selected native search requires an independent connection".into());
            }
        }
        if let Some(main) = &mut config.main {
            // The old explicit native_web_search flag remains an opt-in when no search
            // deployment is configured. A configured global policy always bounds it.
            main.bridge_search = false;
            main.bridge_search_limit = None;
            if let Some(search) = &config.search {
                main.native_web_search &= search.inline();
                main.bridge_search =
                    search.bridge() && !(main.protocol.is_messages() && main.native_web_search);
                main.bridge_search_limit = main.bridge_search.then_some(search.max_results);
            }
        }
        config.main_valid()?;
        if let Some(extract) = &config.extraction {
            extract.validate()?;
        }
        if let Some(budget) = &config.reflection_budget {
            budget.validate()?;
        }
        Ok(config)
    }
    /// `[main]` as it is written. Beside a model file its address and model may both be left empty: each profile
    /// brings its own, checked as it is compiled.
    pub(crate) fn main_valid(&self) -> Result<()> {
        let Some(main) = &self.main else {
            return Ok(());
        };
        if self.model_profiles_file.is_none() || !main.endpoint.is_empty() || !main.model.is_empty()
        {
            return main.validate();
        }
        let mut rest = main.clone();
        rest.endpoint = "http://127.0.0.1/".into();
        rest.model = "profile".into();
        rest.validate()
    }
}

pub fn init(data: &Path, mode: crate::memory::embedding::Mode) -> Result<Owner> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(data)?;
    }
    #[cfg(not(unix))]
    fs::create_dir_all(data)?;
    let owner = Owner::acquire(data)?;
    for name in ["yuki.toml", "SOUL.md", "core.sqlite", "plugin-base-1.0"] {
        if data.join(name).exists() {
            return Err(format!("init preserves existing {name}; use run/migrate").into());
        }
    }
    if crate::host::grants::stable_base() {
        create_file(&data.join("plugin-base-1.0"), b"1.0.0\n")?;
    }
    create_file(
        &data.join("yuki.toml"),
        format!(
            "format_version = 1\nlisten = \"127.0.0.1:0\"\n\n[memory]\nmode = \"{}\"\n",
            mode.label()
        )
        .as_bytes(),
    )?;
    create_file(
        &data.join("SOUL.md"),
        include_bytes!("../character/SOUL.md"),
    )?;
    Ok(owner)
}

fn create_file(path: &Path, bytes: &[u8]) -> Result<()> {
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.open(path)?;
    file.write_all(bytes)?;
    file.sync_all()?;
    Ok(())
}

#[derive(Clone)]
pub struct Owner {
    _file: std::sync::Arc<File>,
    _legacy: Option<std::sync::Arc<File>>,
    /// The lock of a Python Yuki whose database is here, or was.
    _python: Option<std::sync::Arc<File>>,
    pub data: PathBuf,
}

impl Owner {
    pub fn acquire(data: &Path) -> Result<Self> {
        let mut owner = Self::lock_directory(data)?;
        owner._legacy = crate::cutover::writer_guard(&owner.data)?.map(std::sync::Arc::new);
        owner._python = crate::upgrade::host_guard(&owner.data)?.map(std::sync::Arc::new);
        Ok(owner)
    }
    /// The directory's lock, or None while another process writes there. For `upgrade`, which holds the Python
    /// Bot's lock itself.
    pub(crate) fn vacant(data: &Path) -> Result<Option<Self>> {
        let data = data.canonicalize()?;
        let file = Self::lock_file(&data)?;
        match file.try_lock() {
            Ok(()) => Ok(Some(Self {
                _file: std::sync::Arc::new(file),
                _legacy: None,
                _python: None,
                data,
            })),
            Err(std::fs::TryLockError::WouldBlock) => Ok(None),
            Err(std::fs::TryLockError::Error(error)) => Err(error.into()),
        }
    }

    pub(crate) fn lock_directory(data: &Path) -> Result<Self> {
        let data = data.canonicalize()?;
        let file = Self::lock_file(&data)?;
        file.try_lock().map_err(|error| {
            crate::refused(format!("data directory writer unavailable: {error}"))
        })?;
        Ok(Self {
            _file: std::sync::Arc::new(file),
            _legacy: None,
            _python: None,
            data,
        })
    }

    fn lock_file(data: &Path) -> Result<File> {
        let mut options = OpenOptions::new();
        options.read(true).write(true).create(true).truncate(false);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        Ok(options.open(data.join(".owner.lock"))?)
    }
}
