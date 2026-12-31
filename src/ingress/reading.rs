//! What a message asks for, read once. Limits, the routes and Main go by this answer, so a message is not
//! a command to one of them and chat to another.
use super::admit::{Frame, Kind, Segment};
use crate::{Result, commands, host, privacy::confirmation};
use sqlx::SqliteConnection;

pub(crate) enum Ask {
    /// Answered by a model, or by a Work that waits for it.
    Chat,
    /// `/ai forgetme`, or the confirmation of what it showed.
    Forget(confirmation::Request),
    /// The confirmation of a command that waits for one.
    Confirm(i64),
    /// `/ai new` and `/ai compact`, which Main runs in the order of the conversation.
    Session,
    /// Any other `/ai …` this Host answers.
    Command,
    Plugin(host::domain::Command),
}

pub(crate) struct Reading {
    pub text: String,
    pub ask: Ask,
}

impl Reading {
    /// Whether the message counts and is measured as a command.
    pub(crate) fn command(&self) -> bool {
        !matches!(self.ask, Ask::Chat)
    }
}

pub(crate) async fn read(
    conn: &mut SqliteConnection,
    event: i64,
    frame: &Frame,
) -> Result<Reading> {
    let text = words(conn, frame).await?;
    let ask = if frame.answer_work_id.is_some() {
        Ask::Chat
    } else {
        asked(conn, event, frame, &text).await?
    };
    Ok(Reading { text, ask })
}

async fn asked(conn: &mut SqliteConnection, event: i64, frame: &Frame, text: &str) -> Result<Ask> {
    // Deleting oneself takes one's own typed words: no quote, transcription or forward counts.
    let typed = typed(conn, frame).await?;
    if let Some(number) = confirmation::number(text).filter(|n| *n < event) {
        let alone = confirmation::number(&typed) == Some(number)
            && frame
                .segments
                .iter()
                .all(|s| matches!(s, Segment::Text { .. } | Segment::Mention { .. }));
        let waiting: Option<String> = sqlx::query_scalar(
            "SELECT CASE WHEN EXISTS(SELECT 1 FROM own_erasure_previews WHERE event=?1) THEN 'forget'
              WHEN EXISTS(SELECT 1 FROM chat_commands WHERE event=?1 AND state='asked') THEN 'command' END",
        )
        .bind(number)
        .fetch_one(&mut *conn)
        .await?;
        return Ok(match waiting.as_deref() {
            Some(_) if !alone => Ask::Forget(confirmation::Request::Invalid),
            Some("forget") => Ask::Forget(confirmation::Request::Agree(number)),
            Some(_) => Ask::Confirm(number),
            None => Ask::Chat,
        });
    }
    if let Some(line) = commands::command(text) {
        if commands::starts(line, &["forgetme"]) {
            let alone = commands::command(&typed)
                .is_some_and(|line| line.trim().eq_ignore_ascii_case("forgetme"));
            return Ok(Ask::Forget(if alone {
                confirmation::Request::Preview
            } else {
                confirmation::Request::Invalid
            }));
        }
        if commands::session(text).is_some() {
            return Ok(Ask::Session);
        }
        if commands::known(line) {
            return Ok(Ask::Command);
        }
    }
    Ok(match host::domain::command(conn, text).await? {
        Some(command) => Ask::Plugin(command),
        None => Ask::Chat,
    })
}

/// The text of a message, without the mentions of the Bot it starts with when a command, AI_PREFIX or a
/// confirmation follows them. Only the platform's own mentions count, never words that look like one.
pub(crate) async fn words(conn: &mut SqliteConnection, frame: &Frame) -> Result<String> {
    let text = match &frame.text {
        Some(text) => text.clone(),
        None => joined(frame).0,
    };
    let rest = after_own_mentions(conn, frame, &text, frame.text.is_some()).await?;
    Ok(rest.unwrap_or(text))
}

async fn typed(conn: &mut SqliteConnection, frame: &Frame) -> Result<String> {
    let text = joined(frame).0;
    let rest = after_own_mentions(conn, frame, &text, false).await?;
    Ok(rest.unwrap_or(text))
}

/// The text segments as one text, and where each segment starts in it, in characters.
fn joined(frame: &Frame) -> (String, Vec<usize>) {
    let mut text = String::new();
    let mut characters = 0;
    let starts = frame
        .segments
        .iter()
        .map(|segment| {
            let start = characters;
            if let Segment::Text { text: more } = segment {
                characters += more.chars().count();
                text.push_str(more);
            }
            start
        })
        .collect();
    (text, starts)
}

/// `rendered`: a mention's span is a place in `text`. Else it is one in the text segment it names, and a
/// mention that is a segment of its own takes no room.
async fn after_own_mentions(
    conn: &mut SqliteConnection,
    frame: &Frame,
    text: &str,
    rendered: bool,
) -> Result<Option<String>> {
    let shown: Vec<char> = text.chars().collect();
    let starts = joined(frame).1;
    let mut cursor = 0;
    let mut own = false;
    for (index, segment) in frame.segments.iter().enumerate() {
        let Segment::Mention { account, span, .. } = segment else {
            continue;
        };
        let (start, end) = match span {
            Some(span) if rendered => (span.start, span.end),
            Some(span)
                if matches!(frame.segments.get(span.segment), Some(Segment::Text { .. })) =>
            {
                let base = starts[span.segment];
                (base + span.start, base + span.end)
            }
            _ if rendered => continue,
            _ => (starts[index], starts[index]),
        };
        if start < cursor
            || end < start
            || end > shown.len()
            || shown[cursor..start].iter().any(|c| !c.is_whitespace())
        {
            break;
        }
        let bot: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM assignments WHERE account_id=? AND kind='self')",
        )
        .bind(account)
        .fetch_one(&mut *conn)
        .await?;
        if !bot {
            break;
        }
        (cursor, own) = (end, true);
    }
    let rest: String = shown[cursor..].iter().collect();
    let rest = rest.trim();
    Ok((own
        && (rest.starts_with('/')
            || confirmation::number(rest).is_some()
            || crate::settings::get().conversation.calls(rest)))
    .then(|| rest.to_owned()))
}

/// The group switch: whether a line turns the group it is said in on or off. The short and the long form
/// are one command.
pub(crate) fn switch(text: &str) -> Option<bool> {
    let words: Vec<String> = text
        .split_whitespace()
        .map(str::to_ascii_lowercase)
        .collect();
    let words: Vec<&str> = words.iter().map(String::as_str).collect();
    match words[..] {
        ["/ai", "on"] | ["/ai", "admin", "group", "current", "enable"] => Some(true),
        ["/ai", "off"] | ["/ai", "admin", "group", "current", "disable"] => Some(false),
        _ => None,
    }
}

/// The group switch a message is, when it holds nothing else.
pub(super) async fn switched(conn: &mut SqliteConnection, frame: &Frame) -> Result<Option<bool>> {
    if frame.kind != Kind::Message
        || !frame
            .segments
            .iter()
            .all(|s| matches!(s, Segment::Text { .. } | Segment::Mention { .. }))
    {
        return Ok(None);
    }
    Ok(switch(&words(conn, frame).await?))
}

#[cfg(test)]
mod tests {
    use super::switch;
    use crate::commands::{command, known, session};

    /// Upstream's CommandName: what follows `/ai` is a command by its first word, and anything else is chat.
    #[test]
    fn what_the_host_answers_itself_is_a_command() {
        let answered =
            |text: &str| command(text).is_some_and(|l| session(text).is_some() || known(l));
        for text in [
            "/ai",
            "/ai new",
            " /AI Help ",
            "/ai compact 只留結論",
            "/ai memory list",
            "/ai admin",
            "/ai admin memory list",
            "/ai admin session compact",
            "/ai status",
            "/ai ping",
            "/ai secret list",
            "/ai new 話題",
            "/ai on",
        ] {
            assert!(answered(text), "{text}");
        }
        for text in ["/ai 你好", "/ai on extra", "/air status", "new", ""] {
            assert!(!answered(text), "{text}");
        }
    }

    #[test]
    fn a_group_has_one_switch_in_two_forms() {
        for (text, asked) in [
            ("/ai on", Some(true)),
            (" /AI  Off ", Some(false)),
            ("/ai admin group current enable", Some(true)),
            ("/ai admin group current disable", Some(false)),
            ("/ai on extra", None),
            ("on", None),
        ] {
            assert_eq!(switch(text), asked, "{text}");
        }
    }
}
