//! Upstream's limits on what people ask: how often within a minute, commands and chat apart, and how
//! long a message is. They come before the message is a command, a compaction, an answer to a Work or a
//! turn. A refused message uses up nothing, and its sender is told once.
use super::{
    admit,
    group_recovery::{Source, canonical},
    reading::Reading,
};
use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

const MINUTE_MS: i64 = 60_000;
const DAY_MS: i64 = 86_400_000;
pub(crate) const LATE: &str = "请求过于频繁，请稍后再试。";

fn rates() -> [Option<i64>; 2] {
    let limits = &crate::settings::get().limits;
    [limits.per_user, limits.per_group]
}

/// Whether a message accepted just now may go on.
pub(super) async fn admit(
    conn: &mut SqliteConnection,
    event: i64,
    reading: &Reading,
) -> Result<bool> {
    let command = reading.command();
    let notice = if !within(conn, event, command, now()?, rates()).await? {
        LATE.to_owned()
    } else if let Some(most) = crate::settings::get()
        .limits
        .input_characters
        .filter(|most| !command && length(&reading.content) > *most)
    {
        format!("消息过长，请控制在 {most} 个字符以内。")
    } else {
        return Ok(true);
    };
    refuse(conn, event, &notice).await?;
    Ok(false)
}

async fn refuse(conn: &mut SqliteConnection, event: i64, notice: &str) -> Result<()> {
    let claim = admit::claim(conn, event).await?;
    sqlx::query("INSERT INTO limited_inputs(event,execution,notice) VALUES(?,?,?)")
        .bind(event)
        .bind(claim["execution"].as_str().ok_or("missing execution")?)
        .bind(notice)
        .execute(conn)
        .await?;
    Ok(())
}

/// Whether a group switch stored just now may change anything. Its sender is told unless `silent`, which a
/// group that is off is, or nobody here knows them.
pub(super) async fn admit_switch(
    conn: &mut SqliteConnection,
    event: i64,
    silent: bool,
) -> Result<bool> {
    if within(conn, event, true, now()?, rates()).await? {
        return Ok(true);
    }
    if silent {
        return Ok(false);
    }
    sqlx::query("SAVEPOINT refused_switch")
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT OR IGNORE INTO accepted_sources(event_id) VALUES(?)")
        .bind(event)
        .execute(&mut *conn)
        .await?;
    if refuse(conn, event, LATE).await.is_err() {
        sqlx::query("ROLLBACK TO refused_switch")
            .execute(&mut *conn)
            .await?;
    }
    sqlx::query("RELEASE refused_switch").execute(conn).await?;
    Ok(false)
}

/// A group switch QQ's gateway answers itself. No message of it is stored.
pub struct Switch {
    pub source: Source,
    pub enable: bool,
}

/// Whether the limits are set, so that a switch needs counting at all.
pub(crate) fn counts() -> bool {
    rates() != [None, None]
}

/// `allowed`, and whether this is the first time it is asked: only then is a refusal said.
pub(crate) async fn switch(conn: &mut SqliteConnection, switch: &Switch) -> Result<Value> {
    switch_within(conn, switch, now()?, rates()).await
}

pub(crate) async fn switch_within(
    conn: &mut SqliteConnection,
    Switch { source: s, enable }: &Switch,
    now: i64,
    rates: [Option<i64>; 2],
) -> Result<Value> {
    use sha2::{Digest, Sha256};
    let key = json!([s.namespace, s.group, s.sender, s.occurred, enable]).to_string();
    let key = format!("{:x}", Sha256::digest(key.as_bytes()));
    for old in [
        "DELETE FROM limited_switches WHERE at<=?",
        "DELETE FROM limited_switch_messages WHERE at<=?",
    ] {
        sqlx::query(old)
            .bind(now.saturating_sub(DAY_MS))
            .execute(&mut *conn)
            .await?;
    }
    // The first of these messages a Bot hears is the first any other Bot heard, and so on.
    sqlx::query(
        "INSERT INTO limited_switch_messages(source,bot,native,place,at)
         SELECT ?1,?2,?3,count(*),?4 FROM limited_switch_messages WHERE source=?1 AND bot=?2
         ON CONFLICT(source,bot,native) DO NOTHING",
    )
    .bind(&key)
    .bind(&s.bot)
    .bind(&s.native)
    .bind(now)
    .execute(&mut *conn)
    .await?;
    let place: i64 = sqlx::query_scalar(
        "SELECT place FROM limited_switch_messages WHERE source=? AND bot=? AND native=?",
    )
    .bind(&key)
    .bind(&s.bot)
    .bind(&s.native)
    .fetch_one(&mut *conn)
    .await?;
    let before: Option<bool> =
        sqlx::query_scalar("SELECT allowed FROM limited_switches WHERE source=? AND place=?")
            .bind(&key)
            .bind(place)
            .fetch_optional(&mut *conn)
            .await?;
    if let Some(allowed) = before {
        return Ok(json!({"allowed":allowed,"first":false}));
    }
    // Somebody no message of whom is stored yet has only their number.
    let person: Option<String> = sqlx::query_scalar(
        "SELECT coalesce(p.current_root,p.id) FROM accounts a
         JOIN assignments s ON s.account_id=a.id AND s.status!='ended' JOIN persons p ON p.id=s.original_person
         WHERE a.platform='qq' AND a.namespace=? AND a.native=?",
    )
    .bind(&s.namespace)
    .bind(&s.sender)
    .fetch_optional(&mut *conn)
    .await?;
    let person = person.unwrap_or_else(|| json!(["qq", s.namespace, s.sender]).to_string());
    let space = json!(["qq", s.namespace, s.group]).to_string();
    let allowed = count(conn, None, &person, Some(&space), true, now, rates).await?;
    sqlx::query("INSERT INTO limited_switches(source,place,allowed,at) VALUES(?,?,?,?)")
        .bind(key)
        .bind(place)
        .bind(allowed)
        .bind(now)
        .execute(conn)
        .await?;
    Ok(json!({"allowed":allowed,"first":true}))
}

/// Count this request against its sender and its group, unless one of them has no place left. `now` is the
/// time it is let through, whenever it was sent or seen.
pub(crate) async fn within(
    conn: &mut SqliteConnection,
    event: i64,
    command: bool,
    now: i64,
    rates: [Option<i64>; 2],
) -> Result<bool> {
    if rates == [None, None] {
        return Ok(true);
    }
    let row = sqlx::query(
        "SELECT coalesce(p.current_root,p.id,e.account_id) AS person,CASE WHEN d.scope='group' THEN d.space END AS space,e.bot_stage
         FROM events e LEFT JOIN persons p ON p.id=e.raw_actor LEFT JOIN entries d ON d.id=e.entry_id WHERE e.id=?",
    )
    .bind(event)
    .fetch_one(&mut *conn)
    .await?;
    let person: String = row.try_get("person")?;
    // An older entry can spell its group otherwise, and a switch is counted by the one spelling.
    let space: Option<String> = row.try_get("space")?;
    let space = canonical(conn, space.as_deref(), row.try_get("bot_stage")?).await?;
    count(
        conn,
        Some(event),
        &person,
        space.as_deref(),
        command,
        now,
        rates,
    )
    .await
}

async fn count(
    conn: &mut SqliteConnection,
    event: Option<i64>,
    person: &str,
    space: Option<&str>,
    command: bool,
    now: i64,
    [per_user, per_group]: [Option<i64>; 2],
) -> Result<bool> {
    let category = if command { "command" } else { "chat" };
    let since = now.saturating_sub(MINUTE_MS);
    sqlx::query("DELETE FROM admitted_requests WHERE at<=?")
        .bind(since)
        .execute(&mut *conn)
        .await?;
    if let Some(most) = per_user {
        let asked: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM admitted_requests WHERE person=? AND category=?",
        )
        .bind(person)
        .bind(category)
        .fetch_one(&mut *conn)
        .await?;
        if asked >= most {
            return Ok(false);
        }
    }
    if let (Some(most), Some(space)) = (per_group, space) {
        let asked: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM admitted_requests WHERE space=? AND category=?",
        )
        .bind(space)
        .bind(category)
        .fetch_one(&mut *conn)
        .await?;
        if asked >= most {
            return Ok(false);
        }
    }
    sqlx::query("INSERT INTO admitted_requests(event,person,space,category,at) VALUES(?,?,?,?,?)")
        .bind(event)
        .bind(person)
        .bind(space)
        .bind(category)
        .bind(now)
        .execute(conn)
        .await?;
    Ok(true)
}

fn now() -> Result<i64> {
    Ok(i64::try_from(
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_millis(),
    )?)
}

/// The characters upstream counts, without control characters and trailing blanks.
fn length(content: &str) -> usize {
    let lines: Vec<String> = content
        .replace("\r\n", "\n")
        .replace('\r', "\n")
        .split('\n')
        .map(|line| {
            let line: String = line
                .chars()
                .filter(|c| *c == '\t' || !c.is_ascii_control())
                .collect();
            line.trim_end().to_owned()
        })
        .collect();
    lines.join("\n").trim().chars().count()
}

#[cfg(test)]
mod tests {
    use super::{super::reading::content, length};

    #[test]
    fn a_message_is_as_long_as_what_it_asks() {
        for (text, characters) in [
            ("你好", 2),
            ("  你好  \r\n嗎\u{7}  ", 4),
            // Words that look like a mention are none: upstream skips `for mention in message.mentions` only.
            ("[提及Agent] /ai 你好", 16),
            ("/AI  你好", 2),
            ("/air 你好", 7),
            // Without a word that calls the Bot upstream counts the mention as well.
            ("[提及Agent] 你好", 12),
        ] {
            assert_eq!(length(content(text)), characters, "{text}");
        }
    }
}
