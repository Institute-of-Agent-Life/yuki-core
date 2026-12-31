//! Where the Host listens, its database, and the names it goes by.
use super::{Env, Family, Unsupported};
use crate::Result;

pub(crate) struct Settings;

impl Family for Settings {
    const WITHOUT_EFFECT: &'static [Unsupported] = &[
        Unsupported(
            "DATABASE_URL",
            &[
                "sqlite+aiosqlite:///./data/yuki.db",
                "sqlite+aiosqlite:////app/data/yuki.db",
            ],
        ),
        Unsupported("APP_HOST", &["0.0.0.0"]),
        Unsupported("APP_PORT", &["8080"]),
        Unsupported("YUKI_CHARACTER_NAME", &["Yuki"]),
        Unsupported("BOT_ALIASES", &[]),
    ];
    fn read(_env: &Env) -> Result<Self> {
        Ok(Self)
    }
}
