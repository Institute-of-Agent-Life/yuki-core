pub mod assignment;
pub mod entry;
pub mod person;

use crate::Result;
use sqlx::SqliteConnection;

pub(crate) async fn new_id(conn: &mut SqliteConnection) -> Result<String> {
    Ok(sqlx::query_scalar(
        "SELECT lower(hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4' ||
       substr(hex(randomblob(2)),2) || '-' || substr('89ab',1+(random() & 3),1) ||
       substr(hex(randomblob(2)),2) || '-' || hex(randomblob(6)))",
    )
    .fetch_one(conn)
    .await?)
}

/// How `accounts` spells an account number. QQ writes one number as digits with or without zeros
/// in front, as text or as a JSON number; every row and every lookup uses the one without them.
/// A QQ native that is no number is a label an operator chose, and stays as it is.
pub(crate) fn native<'a>(platform: &str, native: &'a str) -> &'a str {
    if platform != "qq" || native.is_empty() || !native.bytes().all(|b| b.is_ascii_digit()) {
        return native;
    }
    match native.trim_start_matches('0') {
        "" => &native[native.len() - 1..],
        number => number,
    }
}
