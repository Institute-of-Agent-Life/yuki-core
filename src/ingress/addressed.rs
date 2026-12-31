//! Whether a group message was said to the Bot: a mention, a command, AI_PREFIX, or a reply to
//! something the Bot sent.
use super::admit::Segment;
use crate::Result;
use sqlx::SqliteConnection;

pub(crate) async fn is(
    conn: &mut SqliteConnection,
    stage: &str,
    segments: &[Segment],
    text: &str,
) -> Result<bool> {
    let command = text
        .split_whitespace()
        .next()
        .is_some_and(|word| word.eq_ignore_ascii_case("/ai"));
    if command || crate::settings::get().conversation.calls(text) {
        return Ok(true);
    }
    for segment in segments {
        let said = match segment {
            Segment::Mention {
                account: Some(account),
                ..
            } => {
                sqlx::query_scalar(
                    "SELECT EXISTS(SELECT 1 FROM assignments WHERE account_id=? AND kind='self' AND status='active')",
                )
                .bind(account)
                .fetch_one(&mut *conn)
                .await?
            }
            Segment::Reply { native_id, .. } => {
                sqlx::query_scalar(
                    "SELECT EXISTS(SELECT 1 FROM social_outbound WHERE stage=? AND locator=?)",
                )
                .bind(stage)
                .bind(native_id)
                .fetch_one(&mut *conn)
                .await?
            }
            _ => false,
        };
        if said {
            return Ok(true);
        }
    }
    Ok(false)
}
