//! Where the Host listens, its database, and the names it goes by.
use super::{Env, Family};
use crate::{Result, config::Config};
use std::{
    ffi::OsStr,
    net::{IpAddr, Ipv4Addr},
    path::{Path, PathBuf},
};

pub(crate) struct Settings {
    host: Option<IpAddr>,
    port: Option<u16>,
    database: Option<PathBuf>,
    /// The name of a new deployment's character. An existing character keeps its own.
    pub(crate) character_name: Option<String>,
    aliases: Option<Vec<String>>,
}

impl Family for Settings {
    fn read(env: &Env) -> Result<Self> {
        let host = env.text("APP_HOST")?.map(|host| {
            if host.eq_ignore_ascii_case("localhost") {
                return Ok(IpAddr::V4(Ipv4Addr::LOCALHOST));
            }
            host.trim_matches(['[', ']'])
                .parse()
                .map_err(|_| crate::refused("APP_HOST must be an IP address or localhost"))
        });
        let database = env.text("DATABASE_URL")?.map(|url| {
            let (kind, path) = url.split_once(":///")?;
            let path = path.split('?').next()?;
            (matches!(kind, "sqlite+aiosqlite" | "sqlite")
                && !path.is_empty()
                && !path.contains(":memory:"))
            .then(|| PathBuf::from(path))
        });
        // Upstream's own file, whose content this Host takes over, or this Host's. Any other name is a
        // database that would stay unread.
        if let Some(Some(database)) = &database
            && !["yuki.db", "core.sqlite"]
                .iter()
                .any(|name| database.file_name() == Some(OsStr::new(name)))
        {
            return Err(crate::refused(
                "DATABASE_URL must name yuki.db or core.sqlite",
            ));
        }
        Ok(Self {
            host: host.transpose()?,
            port: env
                .integer("APP_PORT", 1..=i64::from(u16::MAX))?
                .map(u16::try_from)
                .transpose()?,
            database: match database {
                Some(None) => return Err(crate::refused("DATABASE_URL must name a SQLite file")),
                other => other.flatten(),
            },
            character_name: env.text("YUKI_CHARACTER_NAME")?,
            aliases: env.list("BOT_ALIASES")?,
        })
    }
    fn apply(&self, config: &mut Config, data: &Path) -> Result<()> {
        if let Some(host) = self.host {
            config.listen.set_ip(host);
        }
        if let Some(port) = self.port {
            config.listen.set_port(port);
        }
        if let Some(aliases) = &self.aliases {
            config.bot_aliases.clone_from(aliases);
        }
        // The Host keeps core.sqlite in its data directory. An address of another place cannot
        // be honoured, and starting on an empty database instead would look like lost memory.
        if let Some(database) = &self.database {
            let directory = std::path::absolute(database)?
                .parent()
                .and_then(|parent| parent.canonicalize().ok());
            if directory != Some(data.canonicalize()?) {
                return Err(crate::refused(
                    "DATABASE_URL must name a file in the data directory",
                ));
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::settings::given;

    #[test]
    fn an_address_the_host_cannot_use_is_refused_by_name() {
        for (name, value) in [
            ("APP_HOST", "private.example"),
            ("APP_PORT", "0"),
            ("APP_PORT", "65536"),
            ("APP_PORT", ""),
            ("DATABASE_URL", "postgresql://private.example/yuki"),
            ("DATABASE_URL", "sqlite+aiosqlite:///:memory:"),
            ("DATABASE_URL", "sqlite+aiosqlite:///data/private.db"),
            ("DATABASE_URL", "sqlite+aiosqlite:///data/private/"),
        ] {
            let error = given(&[(name, value)]).err().unwrap().to_string();
            assert!(error.contains(name) && !error.contains("private"), "{name}");
        }
        assert!(given(&[("APP_HOST", "::1"), ("APP_PORT", "8080")]).is_ok());
        for name in ["yuki.db", "core.sqlite", "yuki.db?timeout=30"] {
            let url = format!("sqlite+aiosqlite:///data/{name}");
            assert!(given(&[("DATABASE_URL", &url)]).is_ok(), "{name}");
        }
    }
}
