//! What a message asks for, read once: in the transaction that first accepts it. The answer is kept, and limits,
//! the routes, a waiting Work and Main go by it, so a message is not a command to one of them and chat to
//! another. The rules are upstream's `services/policies.py` and `services/processor.py`.
use super::{
    admit::{Frame, Kind, Segment},
    group_recovery,
};
use crate::{Result, commands, host, identity::assignment, privacy::confirmation};
use sqlx::SqliteConnection;

pub(crate) enum Ask {
    /// Answered by a model, or by a Work that waits for it.
    Chat,
    /// `/ai forgetme`, or the confirmation of what it showed.
    Forget(confirmation::Request),
    /// The confirmation of a command that waits for this person's, in this conversation.
    Confirm(i64),
    /// The number of something that waits for somebody else. To upstream it is chat; here it has one fixed answer.
    Other(i64),
    /// `/ai new` and `/ai compact`, which Main runs in the order of the conversation.
    Session,
    /// Any other `/ai …` this Host answers.
    Command,
    Plugin(host::domain::Command),
}

pub(crate) struct Reading {
    /// The message, without the mentions of the Bot in front of a command.
    pub text: String,
    /// What the length limit counts.
    pub content: String,
    pub ask: Ask,
    start: usize,
}

impl Reading {
    /// Whether the message counts and is measured as a command.
    pub(crate) fn command(&self) -> bool {
        !matches!(self.ask, Ask::Chat | Ask::Other(_))
    }
    /// Upstream runs an agreed deletion before it counts anything.
    pub(super) fn agreed_deletion(&self) -> bool {
        matches!(self.ask, Ask::Forget(confirmation::Request::Agree(_)))
    }
    pub(super) async fn keep(&self, conn: &mut SqliteConnection, event: i64) -> Result<()> {
        let ask = match &self.ask {
            Ask::Chat => "chat",
            Ask::Forget(_) => "forget",
            Ask::Confirm(_) => "confirm",
            Ask::Other(_) => "other",
            Ask::Session => "session",
            Ask::Command => "command",
            Ask::Plugin(_) => "plugin",
        };
        sqlx::query(
            "INSERT INTO message_readings(event,ask,start) VALUES(?,?,?) ON CONFLICT(event) DO NOTHING",
        )
        .bind(event)
        .bind(ask)
        .bind(i64::try_from(self.start)?)
        .execute(conn)
        .await?;
        Ok(())
    }
}

pub(crate) async fn read(
    conn: &mut SqliteConnection,
    event: i64,
    frame: &Frame,
) -> Result<Reading> {
    let shown = Shown::of(frame, true);
    // Upstream gives its own clients no commands: LOCAL_CLIENT_PLATFORMS.
    let local: bool =
        sqlx::query_scalar("SELECT platform IN('app','acp') FROM accounts WHERE id=?")
            .bind(&frame.account)
            .fetch_one(&mut *conn)
            .await?;
    let start = if local {
        0
    } else {
        after_own_mentions(conn, frame, &shown).await?
    };
    let text = shown.from(start);
    let ask = if frame.answer_work_id.is_some() {
        Ask::Chat
    } else {
        asked(conn, event, frame, &shown, &text, local).await?
    };
    let counted = if local { text.as_str() } else { content(&text) };
    Ok(Reading {
        content: counted.to_owned(),
        text,
        ask,
        start,
    })
}

/// Whether a group message nobody addressed to the Bot is one all the same: a plugin's command, or this
/// person's confirmation of what waits for it here.
pub(crate) async fn triggers(conn: &mut SqliteConnection, frame: &Frame) -> Result<bool> {
    Ok(matches!(
        read(conn, i64::MAX, frame).await?.ask,
        Ask::Plugin(_) | Ask::Confirm(_) | Ask::Forget(confirmation::Request::Agree(_))
    ))
}

async fn asked(
    conn: &mut SqliteConnection,
    event: i64,
    frame: &Frame,
    shown: &Shown,
    text: &str,
    local: bool,
) -> Result<Ask> {
    // Deleting oneself takes one's own typed words: no quote, transcription or forward counts.
    let typed = Shown::of(frame, false);
    // A mention beside a confirmation is fine, whoever it is of.
    if let Some(number) = confirmation::number(&shown.unmentioned()).filter(|n| *n < event) {
        let alone = confirmation::number(&typed.unmentioned()) == Some(number)
            && frame
                .segments
                .iter()
                .all(|s| matches!(s, Segment::Text { .. } | Segment::Mention { .. }));
        return Ok(match waiting(conn, frame, number).await? {
            Waiting::Nothing => Ask::Chat,
            Waiting::Others => Ask::Other(number),
            _ if !alone => Ask::Forget(confirmation::Request::Invalid),
            Waiting::Deletion => Ask::Forget(confirmation::Request::Agree(number)),
            Waiting::Command => Ask::Confirm(number),
        });
    }
    if local {
        return Ok(Ask::Chat);
    }
    if let Some(line) = commands::command(text) {
        if commands::starts(line, &["forgetme"]) {
            let start = after_own_mentions(conn, frame, &typed).await?;
            let alone = commands::command(&typed.from(start))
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

enum Waiting {
    Nothing,
    Others,
    Deletion,
    Command,
}

/// What waits under a number for the sender of this message, in the conversation it is said in. It is asked
/// before the message is stored as well, so it goes by the message itself.
async fn waiting(conn: &mut SqliteConnection, frame: &Frame, number: i64) -> Result<Waiting> {
    let sender = assignment::resolve(conn, &frame.account, frame.observed, frame.occurred).await?;
    let spaces = match &frame.space {
        Some(space) => {
            let mut spaces = vec![space.clone()];
            if let Some(group) = group_recovery::group(conn, space, &frame.bot_stage).await? {
                spaces.push(group.space());
                spaces.extend(group_recovery::spellings(conn, &group).await?);
            }
            Some(serde_json::to_string(&spaces)?)
        }
        None => None,
    };
    let (deletion, command, own): (bool, bool, bool) = sqlx::query_as(
        "SELECT EXISTS(SELECT 1 FROM own_erasure_previews WHERE event=?1),
          EXISTS(SELECT 1 FROM chat_commands WHERE event=?1 AND state='asked'),
          EXISTS(SELECT 1 FROM events e JOIN entries d ON d.id=e.entry_id JOIN persons p ON p.id=e.raw_actor
           JOIN persons me ON me.id=?2 JOIN persons root ON root.id=coalesce(me.current_root,me.id)
           WHERE e.id=?1 AND me.enabled AND root.enabled AND coalesce(p.current_root,p.id)=root.id AND d.topic IS ?4
            AND CASE WHEN ?3 IS NULL THEN d.scope='private' AND e.bot_stage=?5
                ELSE d.scope='group' AND d.space IN(SELECT value FROM json_each(?3)) END
            AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id))",
    )
    .bind(number)
    .bind(sender["original"].as_str())
    .bind(spaces)
    .bind(&frame.topic)
    .bind(&frame.bot_stage)
    .fetch_one(conn)
    .await?;
    Ok(match (deletion, command) {
        (false, false) => Waiting::Nothing,
        _ if !own => Waiting::Others,
        (true, _) => Waiting::Deletion,
        _ => Waiting::Command,
    })
}

/// What Main goes by.
pub(crate) struct Stored {
    pub session: bool,
    pub text: String,
}

/// The reading of an accepted message. One accepted before readings were kept is read now.
pub(crate) async fn of(conn: &mut SqliteConnection, event: i64, frame: &Frame) -> Result<Stored> {
    if let Some((ask, start)) = kept(conn, event).await? {
        return Ok(Stored {
            session: ask == "session",
            text: Shown::of(frame, true).from(start),
        });
    }
    let reading = read(conn, event, frame).await?;
    reading.keep(conn, event).await?;
    Ok(Stored {
        session: matches!(reading.ask, Ask::Session),
        text: reading.text,
    })
}

/// The words of an accepted message as they were read.
pub(crate) async fn text(conn: &mut SqliteConnection, event: i64, frame: &Frame) -> Result<String> {
    match kept(conn, event).await? {
        Some((_, start)) => Ok(Shown::of(frame, true).from(start)),
        None => words(conn, frame).await,
    }
}

async fn kept(conn: &mut SqliteConnection, event: i64) -> Result<Option<(String, usize)>> {
    let row: Option<(String, i64)> =
        sqlx::query_as("SELECT ask,start FROM message_readings WHERE event=?")
            .bind(event)
            .fetch_optional(conn)
            .await?;
    Ok(match row {
        Some((ask, start)) => Some((ask, usize::try_from(start)?)),
        None => None,
    })
}

/// The words of a message that has no reading, or whose reading does not matter.
pub(crate) async fn words(conn: &mut SqliteConnection, frame: &Frame) -> Result<String> {
    let shown = Shown::of(frame, true);
    let start = after_own_mentions(conn, frame, &shown).await?;
    Ok(shown.from(start))
}

/// The text of a message with its mentions in it, and where they are.
pub(super) struct Shown {
    text: Vec<char>,
    /// The segment of each mention, and its place in the text, in characters.
    mentions: Vec<(usize, usize, usize)>,
}

impl Shown {
    /// `rendered`: as the gateway wrote it, where it did. Else its typed segments, in which a mention that is a
    /// segment of its own is shown by its label.
    pub(super) fn of(frame: &Frame, rendered: bool) -> Self {
        let rendered = frame.text.as_ref().filter(|_| rendered);
        let mut text: Vec<char> = rendered.map(|t| t.chars().collect()).unwrap_or_default();
        let mut starts = Vec::with_capacity(frame.segments.len());
        let mut mentions = Vec::new();
        let typed =
            |segment: usize| matches!(frame.segments.get(segment), Some(Segment::Text { .. }));
        for (index, segment) in frame.segments.iter().enumerate() {
            starts.push(text.len());
            if rendered.is_some() {
                continue;
            }
            match segment {
                Segment::Text { text: more } => text.extend(more.chars()),
                Segment::Mention {
                    label,
                    native,
                    span,
                    ..
                } if !span.as_ref().is_some_and(|s| typed(s.segment)) => {
                    let name = Some(label.trim())
                        .filter(|label| !label.is_empty())
                        .or(native.as_deref())
                        .unwrap_or_default();
                    text.push('@');
                    text.extend(name.trim_start_matches('@').chars());
                    mentions.push((index, starts[index], text.len()));
                }
                _ => {}
            }
        }
        for (index, segment) in frame.segments.iter().enumerate() {
            let Segment::Mention {
                span: Some(span), ..
            } = segment
            else {
                continue;
            };
            let base = match rendered {
                Some(_) => 0,
                None if typed(span.segment) => starts[span.segment],
                None => continue,
            };
            let (start, end) = (base + span.start, base + span.end);
            if start <= end && end <= text.len() {
                mentions.push((index, start, end));
            }
        }
        mentions.sort_by_key(|(index, start, _)| (*start, *index));
        Self { text, mentions }
    }
    fn from(&self, start: usize) -> String {
        let rest: String = self.text.iter().skip(start).collect();
        if start == 0 {
            rest
        } else {
            rest.trim().to_owned()
        }
    }
    pub(super) fn text(&self) -> String {
        self.from(0)
    }
    pub(super) fn spans(&self) -> impl Iterator<Item = (usize, usize)> + '_ {
        self.mentions.iter().map(|(_, start, end)| (*start, *end))
    }
    fn unmentioned(&self) -> String {
        let within = |at: usize| self.spans().any(|(start, end)| (start..end).contains(&at));
        let left = self.text.iter().enumerate().filter(|(at, _)| !within(*at));
        left.map(|(_, c)| *c).collect()
    }
}

/// Where the words of a message begin: after the mentions of the Bot in front, when a command, AI_PREFIX or a
/// confirmation follows them. Only the platform's own mentions count, never words that look like one, and only of
/// an account that was a Bot's when it was said.
async fn after_own_mentions(
    conn: &mut SqliteConnection,
    frame: &Frame,
    shown: &Shown,
) -> Result<usize> {
    let said = frame.occurred.unwrap_or(frame.observed);
    let mut cursor = 0;
    for (index, start, end) in &shown.mentions {
        let Segment::Mention {
            account: Some(account),
            ..
        } = &frame.segments[*index]
        else {
            break;
        };
        if *start < cursor
            || shown.text[cursor..*start]
                .iter()
                .any(|c| !c.is_whitespace())
        {
            break;
        }
        let bot: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM assignments WHERE account_id=?1 AND kind='self' AND (ended_at IS NULL OR ?2<ended_at))
              AND NOT EXISTS(SELECT 1 FROM assignments WHERE account_id=?1 AND kind='person'
               AND coalesce(started_at,first_observed)<=?2 AND (ended_at IS NULL OR ?2<ended_at))",
        )
        .bind(account)
        .bind(said)
        .fetch_one(&mut *conn)
        .await?;
        if !bot {
            break;
        }
        cursor = *end;
    }
    let rest = shown.from(cursor);
    let rest = rest.trim();
    let asks = rest.starts_with('/')
        || confirmation::number(rest).is_some()
        || crate::settings::get().conversation.calls(rest);
    Ok(if asks { cursor } else { 0 })
}

/// What upstream measures: what follows the word that calls the Bot, or the whole message.
pub(super) fn content(text: &str) -> &str {
    let said = text.trim();
    let after = commands::command(text).or_else(|| {
        let conversation = &crate::settings::get().conversation;
        conversation
            .prefix()
            .filter(|_| conversation.calls(said))
            .and_then(|prefix| said.strip_prefix(prefix))
    });
    after
        .map(str::trim)
        .filter(|rest| !rest.is_empty())
        .unwrap_or(text)
}

/// The group switch: whether a line turns the group it is said in on or off. The short and the long form
/// are one command.
pub(crate) fn switch(text: &str) -> Option<bool> {
    let words: Vec<String> = commands::command(text)?
        .split_whitespace()
        .map(str::to_ascii_lowercase)
        .collect();
    let words: Vec<&str> = words.iter().map(String::as_str).collect();
    match words[..] {
        ["on"] | ["admin", "group", "current", "enable"] => Some(true),
        ["off"] | ["admin", "group", "current", "disable"] => Some(false),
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
        for text in [
            "/ai 你好",
            "/ai on extra",
            "/air status",
            "new",
            "",
            // Upstream: `lower == "/ai" or lower.startswith("/ai ")`.
            "/ai\nnew",
            "/ai\tstatus",
        ] {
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
            ("/ai\toff", None),
            ("/ai\non", None),
        ] {
            assert_eq!(switch(text), asked, "{text}");
        }
    }
}
