//! Whether a group message was said to the Bot: a mention, a command, AI_PREFIX, a reply to something
//! the Bot said, or a call by its name.
use super::{
    admit::{Frame, Segment},
    group_recovery,
    reading::Shown,
};
use crate::Result;
use sqlx::SqliteConnection;

pub(crate) async fn is(conn: &mut SqliteConnection, frame: &Frame) -> Result<bool> {
    let shown = Shown::of(frame, true);
    let text = shown.text();
    if crate::commands::command(&text).is_some() || crate::settings::get().conversation.calls(&text)
    {
        return Ok(true);
    }
    let place = (
        frame.space.as_deref().unwrap_or_default(),
        frame.topic.as_deref(),
    );
    for segment in &frame.segments {
        let said = match segment {
            Segment::Mention {
                account: Some(account),
                ..
            } => {
                // A Bot that is switched off is still her, as upstream's normalizer.py:310 has every presence.
                sqlx::query_scalar(
                    "SELECT EXISTS(SELECT 1 FROM assignments WHERE account_id=? AND kind='self')",
                )
                .bind(account)
                .fetch_one(&mut *conn)
                .await?
            }
            Segment::Reply {
                native_id,
                snapshot,
            } => {
                snapshot.as_ref().is_some_and(|quoted| quoted.ours)
                    || answers(conn, &frame.bot_stage, place, native_id).await?
            }
            _ => false,
        };
        if said {
            return Ok(true);
        }
    }
    Ok(calls(
        &text,
        shown.spans(),
        &crate::operator::domain::names(conn).await?,
    ))
}

/// The same of a stored message.
pub(crate) async fn stored(conn: &mut SqliteConnection, envelope: &str) -> Result<bool> {
    match serde_json::from_str(envelope) {
        Ok(frame) => is(conn, &frame).await,
        Err(_) => Ok(false),
    }
}

/// Whether the message this reply names is the Bot's: one it sent through this Host, or its account said
/// elsewhere. A platform's message ID is only looked for in the conversation the reply is in, and names nobody
/// when another person's message there has it too.
async fn answers(
    conn: &mut SqliteConnection,
    stage: &str,
    (space, topic): (&str, Option<&str>),
    native: &str,
) -> Result<bool> {
    let mut spaces = vec![space.to_owned()];
    if let Some(group) = group_recovery::group(conn, space, stage).await? {
        spaces.extend(group_recovery::spellings(conn, &group).await?);
    }
    Ok(sqlx::query_scalar(
        "WITH here AS(SELECT id FROM entries WHERE scope='group' AND topic IS ?4
           AND space IN(SELECT value FROM json_each(?3))),
         named(own) AS(
          SELECT 1 FROM social_outbound WHERE stage=?1 AND locator=?2 AND entry IN(SELECT id FROM here)
          UNION ALL SELECT coalesce(s.kind='self',0) FROM event_locators l JOIN events e ON e.id=l.event_id
           JOIN assignments heard ON heard.id=l.receiver JOIN assignments now ON now.account_id=heard.account_id
           LEFT JOIN assignments s ON s.id=e.actor_stage WHERE now.id=?1 AND l.native_id=?2
            AND e.entry_id IN(SELECT id FROM here) AND json_extract(e.envelope,'$.kind') IN('message','echo'))
         SELECT coalesce(min(own),0)=1 FROM named",
    )
    .bind(stage)
    .bind(native)
    .bind(serde_json::to_string(&spaces)?)
    .bind(topic)
    .fetch_one(conn)
    .await?)
}

/// Whether the text calls one of the names. A Latin edge of a name may not touch another ASCII
/// letter or digit. What a mention shows is the name of its target, and calls nobody.
fn calls(text: &str, mentions: impl Iterator<Item = (usize, usize)>, names: &[String]) -> bool {
    let mut shown: Vec<char> = text.chars().collect();
    for (start, end) in mentions {
        let end = end.min(shown.len());
        if start < end {
            shown[start..end].fill(' ');
        }
    }
    let text = shown.iter().collect::<String>().to_lowercase();
    let latin = |edge: Option<char>| edge.is_some_and(|c| c.is_ascii_alphanumeric());
    names.iter().any(|name| {
        let name = name.trim().to_lowercase();
        !name.is_empty()
            && text.char_indices().any(|(at, _)| {
                text[at..].strip_prefix(name.as_str()).is_some_and(|rest| {
                    !(latin(name.chars().next()) && latin(text[..at].chars().next_back())
                        || latin(name.chars().next_back()) && latin(rest.chars().next()))
                })
            })
    })
}

#[cfg(test)]
mod tests {
    use super::calls;

    /// Upstream's cases N1 to N4, N8 and N9 of test_name_call_e2e.py.
    #[test]
    fn a_name_calls_the_bot_only_as_a_word_of_its_own() {
        let called = |text: &str, names: &[&str]| {
            let names: Vec<_> = names.iter().map(|name| name.to_string()).collect();
            calls(text, std::iter::empty(), &names)
        };
        for text in [
            "Yuki 今天在吗",
            "问问yuki吧",
            "YUKI，看这个",
            "Yukiko 和 Yuki",
        ] {
            assert!(called(text, &["Yuki"]), "{text}");
        }
        for text in ["Yukiko 你好", "ayuki 和 yukihira", "Yuki2 在吗", "同意"] {
            assert!(!called(text, &["Yuki"]), "{text}");
        }
        assert!(called("Aria 在吗", &["Aria"]) && !called("Yuki 在吗", &["Aria"]));
        assert!(called("小雪在吗", &["Yuki", "小雪"]));
        assert!(!called("在吗", &["", " "]));
        assert!(!calls("@Yuki 在吗", [(0, 5)].into_iter(), &["Yuki".into()]));
        assert!(calls("@Yuki Yuki", [(0, 5)].into_iter(), &["Yuki".into()]));
        assert!(calls("Yuki", [(9, 12)].into_iter(), &["Yuki".into()]));
    }
}
