//! A message that quotes one this Host never stored: upstream reads every quoted message with `get_msg`, this Host
//! only the ones it has nothing of. A quoted message that was forgotten is one it has, and is never asked for, nor is
//! what somebody forgotten said put back by a quote.
use super::{Inner, frame, takeover};
use crate::{
    Result,
    ingress::{
        admit::{QuotedMedia, Segment},
        group_recovery::number,
    },
};
use serde_json::{Value, json};
use std::{
    sync::{Arc, atomic::Ordering},
    time::Duration,
};
use tokio::sync::oneshot;

/// Where a message has a quote with nothing but the number of what it quotes, and that number.
fn bare(packet: &Value) -> Option<(usize, String)> {
    let (position, part) = packet["message"]
        .as_array()?
        .iter()
        .enumerate()
        .find(|(_, part)| part["type"] == "reply")?;
    part["data"]["text"]
        .as_str()
        .is_none_or(str::is_empty)
        .then(|| frame::id(&part["data"]["id"]))
        .flatten()
        .map(|id| (position, id))
}

/// Whether this message, new here and heard by this Bot, quotes one that was never stored.
pub(super) async fn unknown(inner: &Inner, bot: &str, packet: &Value) -> bool {
    if packet["post_type"] != "message" || frame::ignored(packet) {
        return false;
    }
    let (Some((_, quoted)), Some(own)) = (bare(packet), frame::id(&packet["message_id"])) else {
        return false;
    };
    if packet["message_type"] == "group" {
        let Some(group) = number(&packet["group_id"]) else {
            return false;
        };
        if !takeover::heard(inner, bot, &group).await {
            return false;
        }
    }
    known(inner, bot, &quoted, &own)
        .await
        .is_ok_and(|known| !known)
}

async fn known(inner: &Inner, bot: &str, quoted: &str, own: &str) -> Result<bool> {
    let mut reader = inner.store.readers().acquire().await?;
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM event_locators l JOIN assignments heard ON heard.id=l.receiver
           JOIN assignments now ON now.account_id=heard.account_id WHERE now.id=?1 AND l.native_id IN(?2,?3))
          OR EXISTS(SELECT 1 FROM social_outbound WHERE stage=?1 AND locator=?2)",
    )
    .bind(inner.stage(bot))
    .bind(quoted)
    .bind(own)
    .fetch_one(&mut *reader)
    .await?)
}

pub(super) async fn received(inner: Arc<Inner>, bot: String, session: u64, mut packet: Value) {
    if let Some((position, quoted)) = bare(&packet)
        && let Ok(message) = asked(&inner, &bot, session, &quoted).await
        && let Ok(Some(quote)) = said(&inner, &message).await
    {
        let data = &mut packet["message"][position]["data"];
        data["text"] = json!(quote.words);
        data["media"] = json!(quote.media);
        data["ours"] = json!(quote.ours);
        data["author"] = json!(quote.author);
    }
    let before = takeover::count(&inner);
    match frame::receive(&inner, &bot, &packet, true).await {
        Ok(None) if takeover::missed(&inner, &bot, &packet, before).await => {
            takeover::late(inner, bot, packet).await;
        }
        Err(error) => {
            super::conflicts(&bot, &error);
        }
        Ok(_) => {}
    }
}

/// Whether what a message quotes was found to be the Bot's own, which makes it a message to the Bot.
pub(super) fn ours(packet: &Value) -> bool {
    packet["message"]
        .as_array()
        .into_iter()
        .flatten()
        .any(|part| part["type"] == "reply" && part["data"]["ours"] == true)
}

async fn asked(inner: &Inner, bot: &str, session: u64, quoted: &str) -> Result<Value> {
    let reply = {
        let echo = format!(
            "quote-{session}-{}",
            inner.next.fetch_add(1, Ordering::Relaxed)
        );
        let mut active = inner.active.lock().unwrap();
        let peer = active
            .get_mut(bot)
            .filter(|peer| peer.session == session)
            .ok_or("connection changed")?;
        peer.probes.retain(|_, waiting| !waiting.is_closed());
        if peer.probes.len() >= 32 {
            return Err("receiver busy".into());
        }
        let id = quoted
            .parse::<i64>()
            .map_or_else(|_| json!(quoted), |id| json!(id));
        let action = json!({"action":"get_msg","params":{"message_id":id},"echo":echo});
        let (sender, reply) = oneshot::channel();
        peer.tx.try_send(action.to_string())?;
        peer.probes.insert(echo, sender);
        reply
    };
    let mut answer: Value = tokio::time::timeout(Duration::from_secs(3), reply).await??;
    if answer["status"] != "ok" || answer["retcode"] != 0 {
        return Err("quoted message unavailable".into());
    }
    Ok(answer["data"].take())
}

/// What a quoted message says, its attachments, whether a Bot of this deployment said it, and who wrote it.
struct Said {
    words: String,
    media: Vec<QuotedMedia>,
    ours: bool,
    author: Option<String>,
}

/// None when the quoted message has no words, or when somebody forgotten wrote it or is mentioned in it.
async fn said(inner: &Inner, message: &Value) -> Result<Option<Said>> {
    let author = frame::user(&message["sender"]["user_id"]);
    let (mut parts, names): (Vec<Segment>, Vec<Option<String>>) =
        match message["message"].as_array() {
            Some(items) => items
                .iter()
                .take(256)
                .enumerate()
                .filter_map(|(index, item)| frame::segment(index, item).transpose())
                .collect::<Result<Vec<_>>>()?
                .into_iter()
                .unzip(),
            None => match message["message"].as_str() {
                Some(text) => (vec![Segment::Text { text: text.into() }], vec![None]),
                None => return Ok(None),
            },
        };
    let mut people: Vec<&str> = parts
        .iter()
        .filter_map(|part| match part {
            Segment::Mention {
                native: Some(native),
                ..
            } => Some(native.as_str()),
            _ => None,
        })
        .collect();
    people.extend(author.as_deref());
    let forgotten: bool = {
        let mut reader = inner.store.readers().acquire().await?;
        sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM json_each(?) n JOIN accounts a ON a.platform='qq' AND a.namespace=? AND a.native=n.value
              JOIN assignments s ON s.account_id=a.id JOIN forgotten_people f ON f.person=s.original_person)",
        )
        .bind(serde_json::to_string(&people)?)
        .bind(&inner.namespace)
        .fetch_one(&mut *reader)
        .await?
    };
    if forgotten {
        return Ok(None);
    }
    let media = attachments(&parts);
    let bots = inner.bots.keys().map(String::as_str).collect();
    let text = super::projection::render(&mut parts, &names, &bots);
    let text = shown(&text, &parts);
    let ours = author
        .as_ref()
        .is_some_and(|author| inner.bots.contains_key(author));
    Ok((!text.is_empty()).then(|| Said {
        words: text.chars().take(8000).collect(),
        media,
        ours,
        author,
    }))
}

/// The attachments of a message, each under the number it has there: what is no text, mention, face or quote counts.
fn attachments(parts: &[Segment]) -> Vec<QuotedMedia> {
    parts
        .iter()
        .filter(|part| matches!(part, Segment::Media { .. } | Segment::Opaque { .. }))
        .enumerate()
        .filter_map(|(slot, part)| match part {
            Segment::Media {
                kind,
                reference,
                onebot,
                ..
            } if kind != "forward" => Some(QuotedMedia {
                slot,
                kind: kind.clone(),
                reference: reference.clone(),
                onebot: onebot.clone(),
            }),
            _ => None,
        })
        .collect()
}

/// The text with each mention that has a name under it.
fn shown(text: &str, parts: &[Segment]) -> String {
    let letters: Vec<char> = text.chars().collect();
    let mut out = String::new();
    let mut last = 0;
    for part in parts {
        if let Segment::Mention {
            label,
            span: Some(span),
            ..
        } = part
            && !label.is_empty()
            && last <= span.start
            && span.start < span.end
            && span.end <= letters.len()
        {
            out.extend(&letters[last..span.start]);
            out.push('@');
            out.push_str(label);
            last = span.end;
        }
    }
    out.extend(&letters[last..]);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_quote_is_read_only_when_it_brings_no_words() {
        let quoting = |data: Value| json!({"message":[{"type":"reply","data":data},{"type":"text","data":{"text":"嗯"}}]});
        assert_eq!(bare(&quoting(json!({"id":"7"}))), Some((0, "7".into())));
        assert_eq!(
            bare(&quoting(json!({"id":7,"text":""}))),
            Some((0, "7".into()))
        );
        assert_eq!(bare(&quoting(json!({"id":7,"text":"旧话"}))), None);
        assert_eq!(bare(&json!({"message":"[CQ:reply,id=7]"})), None);
    }

    #[test]
    fn a_quoted_mention_reads_as_the_name_it_was_sent_with() {
        let items = [
            json!({"type":"at","data":{"qq":"1002","name":"捕获旧群名片"}}),
            json!({"type":"text","data":{"text":" 原引用 "}}),
            json!({"type":"at","data":{"qq":"1003"}}),
        ];
        let (mut parts, names): (Vec<Segment>, Vec<Option<String>>) = items
            .iter()
            .enumerate()
            .map(|(index, item)| frame::segment(index, item).unwrap().unwrap())
            .unzip();
        let text = super::super::projection::render(&mut parts, &names, &Default::default());
        assert_eq!(shown(&text, &parts), "@捕获旧群名片 原引用 [提及1003]");
    }
}
