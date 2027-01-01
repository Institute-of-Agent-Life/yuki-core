//! `/ai link <code>` from a paused person or account. Upstream answers it before it looks at who the sender is
//! (`services/processor.py` `_handle_input`): the code alone lets the person it was issued for take them in.
//! Nothing of the message is stored, like everything else a paused person says.
use super::Inner;
use crate::{
    Result,
    commands::{command, local},
    host::personal::{Request, credentials},
    identity::assignment,
    ingress::{admit::Frame, reading},
    store::Mutation,
};
use serde_json::json;
use std::sync::atomic::Ordering;

pub(super) async fn paused(inner: &Inner, bot: &str, frame: &Frame) -> Result<()> {
    let (code, person) = {
        let mut reader = inner.store.readers().acquire().await?;
        let words = reading::words(&mut reader, frame).await?;
        let Some((name, code)) =
            command(&words).map(|line| line.split_once(char::is_whitespace).unwrap_or((line, "")))
        else {
            return Ok(());
        };
        if !name.eq_ignore_ascii_case("link") {
            return Ok(());
        }
        let held = assignment::resolve(&mut reader, &frame.account, frame.observed, frame.occurred)
            .await?;
        // What somebody forgotten said before they were is nobody's to join with.
        if held["status"] == "ended" {
            return Ok(());
        }
        let Some(person) = held["original"].as_str() else {
            return Ok(());
        };
        (code.trim().to_owned(), person.to_owned())
    };
    let text = if code.split_whitespace().count() > 1 {
        local::LINK
    } else {
        let request = Request::Join(person, credentials::hash(&code));
        let joined = inner
            .store
            .write(Mutation::Personal(Box::new(request)))
            .await;
        // Any other failure is nothing to tell a sender, and none of the connection's.
        let Ok((_, text)) = local::linked(joined.map(|joined| joined["merged"] == true)) else {
            return Ok(());
        };
        text
    };
    answer(inner, bot, &frame.account, text).await
}

async fn answer(inner: &Inner, bot: &str, account: &str, text: &str) -> Result<()> {
    let native: String = sqlx::query_scalar("SELECT native FROM accounts WHERE id=?")
        .bind(account)
        .fetch_one(inner.store.readers())
        .await?;
    let user: i64 = native.parse()?;
    if let Some(peer) = inner.active.lock().unwrap().get(bot) {
        let payload = json!({"action":"send_private_msg","params":{"user_id":user,"message":text},
            "echo":format!("control-{}-{}",peer.session,inner.next.fetch_add(1,Ordering::Relaxed))});
        let _ = peer.tx.try_send(payload.to_string());
    }
    Ok(())
}
