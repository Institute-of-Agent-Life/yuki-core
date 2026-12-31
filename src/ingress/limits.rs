//! Upstream's limits on what people ask: how often within a minute, commands and chat apart, and how
//! long a message is. They come before the message is a command, a compaction, an answer to a Work or a
//! turn. A refused message uses up nothing, and its sender is told once.
use super::admit::{self, Frame, Segment};
use crate::Result;
use sqlx::{Row, SqliteConnection};

const MINUTE_MS: i64 = 60_000;

/// Whether a message accepted just now may go on. One accepted before keeps the answer it had.
pub(super) async fn admit(
    conn: &mut SqliteConnection,
    event: i64,
    frame: &Frame,
    accepted_now: bool,
) -> Result<bool> {
    let limits = &crate::settings::get().limits;
    if !accepted_now {
        let refused: bool =
            sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM limited_inputs WHERE event=?)")
                .bind(event)
                .fetch_one(conn)
                .await?;
        return Ok(!refused);
    }
    let rates = [limits.per_user, limits.per_group];
    if rates == [None, None] && limits.input_characters.is_none() {
        return Ok(true);
    }
    let text = spoken(frame);
    let command = frame.answer_work_id.is_none() && is_command(conn, frame, &text).await?;
    let notice = if !within(conn, event, command, rates).await? {
        "请求过于频繁，请稍后再试。".to_owned()
    } else if let Some(most) = limits
        .input_characters
        .filter(|most| !command && length(&text) > *most)
    {
        format!("消息过长，请控制在 {most} 个字符以内。")
    } else {
        return Ok(true);
    };
    let claim = admit::claim(conn, event).await?;
    sqlx::query("INSERT INTO limited_inputs(event,execution,notice) VALUES(?,?,?)")
        .bind(event)
        .bind(claim["execution"].as_str().ok_or("missing execution")?)
        .bind(notice)
        .execute(conn)
        .await?;
    Ok(false)
}

/// Count this request against its sender and its group, unless one of them has no place left.
pub(crate) async fn within(
    conn: &mut SqliteConnection,
    event: i64,
    command: bool,
    [per_user, per_group]: [Option<i64>; 2],
) -> Result<bool> {
    if per_user.is_none() && per_group.is_none() {
        return Ok(true);
    }
    let category = if command { "command" } else { "chat" };
    let row = sqlx::query(
        "SELECT e.observed_at,coalesce(p.current_root,p.id) AS person,
          CASE WHEN d.scope='group' THEN d.space END AS space
         FROM events e JOIN persons p ON p.id=e.raw_actor JOIN entries d ON d.id=e.entry_id WHERE e.id=?",
    )
    .bind(event)
    .fetch_one(&mut *conn)
    .await?;
    let at: i64 = row.try_get("observed_at")?;
    let person: String = row.try_get("person")?;
    let space: Option<String> = row.try_get("space")?;
    let since = at.saturating_sub(MINUTE_MS);
    sqlx::query("DELETE FROM admitted_requests WHERE at<=?")
        .bind(since)
        .execute(&mut *conn)
        .await?;
    if let Some(most) = per_user {
        let asked: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM admitted_requests WHERE person=? AND category=? AND at>?",
        )
        .bind(&person)
        .bind(category)
        .bind(since)
        .fetch_one(&mut *conn)
        .await?;
        if asked >= most {
            return Ok(false);
        }
    }
    if let (Some(most), Some(space)) = (per_group, &space) {
        let asked: i64 = sqlx::query_scalar(
            "SELECT count(*) FROM admitted_requests WHERE space=? AND category=? AND at>?",
        )
        .bind(space)
        .bind(category)
        .bind(since)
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
        .bind(at)
        .execute(conn)
        .await?;
    Ok(true)
}

fn spoken(frame: &Frame) -> String {
    frame.text.clone().unwrap_or_else(|| typed(frame))
}

fn typed(frame: &Frame) -> String {
    frame
        .segments
        .iter()
        .filter_map(|segment| match segment {
            Segment::Text { text } => Some(text.as_str()),
            _ => None,
        })
        .collect()
}

/// Whether this Host or a plugin answers the message as a command, which no model reads.
async fn is_command(conn: &mut SqliteConnection, frame: &Frame, text: &str) -> Result<bool> {
    if own_command(text) || own_command(&typed(frame)) {
        return Ok(true);
    }
    // The answer to a preview of what /ai forgetme deletes.
    if typed(frame).trim_start().starts_with("确认")
        && sqlx::query_scalar::<_, bool>("SELECT EXISTS(SELECT 1 FROM own_erasure_previews)")
            .fetch_one(&mut *conn)
            .await?
    {
        return Ok(true);
    }
    Ok(crate::host::domain::command(conn, text).await?.is_some())
}

fn own_command(text: &str) -> bool {
    let words: Vec<String> = text
        .split_whitespace()
        .take(3)
        .map(str::to_ascii_lowercase)
        .collect();
    let words: Vec<&str> = words.iter().map(String::as_str).collect();
    matches!(
        words[..],
        ["/ai", "new" | "help"]
            | ["/ai", "compact" | "memory" | "forgetme", ..]
            | ["/ai", "admin", "memory"]
    )
}

/// The characters upstream counts: what follows a leading mention of the Bot and the word that calls
/// it, without control characters and trailing blanks.
fn length(text: &str) -> usize {
    let mut asked = text.trim();
    while let Some(rest) = asked.strip_prefix("[提及Agent]") {
        asked = rest.trim_start();
    }
    let prefix = crate::settings::get().conversation.prefix();
    let content = ["/ai"]
        .into_iter()
        .chain(prefix)
        .find_map(|word| {
            let head = asked.get(..word.len())?;
            let called = head == word || word == "/ai" && head.eq_ignore_ascii_case(word);
            asked[word.len()..].strip_prefix(' ').filter(|_| called)
        })
        .map(str::trim)
        .filter(|content| !content.is_empty())
        .unwrap_or(text);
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
    use super::{length, own_command};

    #[test]
    fn what_the_host_answers_itself_is_a_command() {
        for text in [
            "/ai new",
            " /AI Help ",
            "/ai compact 只留結論",
            "/ai memory list",
            "/ai admin memory list",
            "/ai forgetme",
        ] {
            assert!(own_command(text), "{text}");
        }
        for text in ["/ai", "/ai new 話題", "/ai 你好", "/ai admin", "new", ""] {
            assert!(!own_command(text), "{text}");
        }
    }

    #[test]
    fn a_message_is_as_long_as_what_it_asks() {
        for (text, characters) in [
            ("你好", 2),
            ("  你好  \r\n嗎\u{7}  ", 4),
            ("[提及Agent] /ai 你好", 2),
            ("/AI  你好", 2),
            ("/air 你好", 7),
            // Without a word that calls the Bot upstream counts the mention as well.
            ("[提及Agent] 你好", 12),
        ] {
            assert_eq!(length(text), characters, "{text}");
        }
    }
}
