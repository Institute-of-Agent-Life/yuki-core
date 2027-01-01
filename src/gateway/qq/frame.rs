use super::{GroupPolicy, Inner};
use crate::{
    Result,
    ingress::{
        addressed,
        admit::{self, Frame, Kind, Segment, Sender},
        group_recovery::{Group, number},
        reading, space_name, takeover,
    },
    store::Mutation,
};
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    sync::OnceLock,
    time::{SystemTime, UNIX_EPOCH},
};

pub(super) fn id(value: &Value) -> Option<String> {
    match value {
        Value::String(s) if !s.is_empty() => Some(s.clone()),
        Value::Number(n) if n.is_i64() || n.is_u64() => Some(n.to_string()),
        _ => None,
    }
}

/// The account number a frame or a header names, in the one spelling the database has.
pub(super) fn user(value: &Value) -> Option<String> {
    let number = id(value)?;
    let number = number.trim();
    (!number.is_empty() && number.bytes().all(|b| b.is_ascii_digit()))
        .then(|| crate::identity::native("qq", number).to_owned())
}

async fn account(inner: &Inner, native: &str, observe: bool) -> Result<Option<String>> {
    let existing = sqlx::query_scalar(
        "SELECT id FROM accounts WHERE platform='qq' AND namespace=? AND native=?",
    )
    .bind(&inner.namespace)
    .bind(native)
    .fetch_optional(inner.store.readers())
    .await?;
    if existing.is_some() || !observe {
        return Ok(existing);
    }
    let result = inner
        .store
        .write(Mutation::ObserveQqAccount(
            inner.namespace.clone(),
            native.into(),
        ))
        .await?;
    Ok(Some(
        result.as_str().ok_or("missing observed account")?.into(),
    ))
}

fn face(id: &str) -> Option<String> {
    static FACES: OnceLock<HashMap<String, String>> = OnceLock::new();
    FACES
        .get_or_init(|| {
            serde_json::from_str(include_str!("../../../config/qq_face_map.json"))
                .expect("checked-in QQ face map")
        })
        .get(id)
        .cloned()
}

/// The file name a segment gives, which is not what its file is fetched by.
type Named = (Segment, Option<String>);

/// One OneBot segment as it stands, without whose account a mention names.
pub(super) fn segment(index: usize, item: &Value) -> Result<Option<Named>> {
    let data = &item["data"];
    let segment = match item["type"].as_str() {
        Some("text") => Segment::Text {
            text: data["text"].as_str().unwrap_or("").into(),
        },
        Some("at") => {
            let native = if data["qq"] == "all" {
                "all".to_owned()
            } else if let Some(native) = user(&data["qq"]) {
                native
            } else {
                return Ok(None);
            };
            Segment::Mention {
                account: None,
                label: if native == "all" {
                    "全体成员".into()
                } else {
                    data["name"].as_str().unwrap_or("").into()
                },
                span: Some(crate::ingress::admit::Span {
                    segment: index,
                    start: 0,
                    end: 0,
                }),
                native: Some(native),
            }
        }
        Some("face") => {
            let native = id(&data["id"]).ok_or("face lacks id")?;
            Segment::Face {
                id: native.clone(),
                label: face(&native),
            }
        }
        Some("forward") => Segment::Media {
            kind: "forward".into(),
            onebot: None,
            sticker: None,
            name: None,
            // One that lacks it cannot be opened, and is still a message (upstream `forward_locator_missing`).
            reference: id(&data["id"]).unwrap_or_default(),
        },
        Some("reply") => Segment::Reply {
            native_id: id(&data["id"]).ok_or("reply lacks locator")?,
            snapshot: data["text"].as_str().filter(|s| !s.is_empty()).map(|text| {
                admit::ReplySnapshot {
                    text: text.into(),
                    segments: vec![],
                    attachments: vec![],
                    author: id(&data["author"]),
                    // What `quote` read with the text.
                    media: serde_json::from_value(data["media"].clone()).unwrap_or_default(),
                    ours: data["ours"] == true,
                }
            }),
        },
        Some(kind @ ("image" | "record" | "video" | "file")) => {
            let onebot = if kind == "file" {
                id(&data["file_id"]).map(|file_id| {
                    Box::new(admit::OneBotFile {
                        file_id,
                        busid: id(&data["busid"]).and_then(|s| s.parse().ok()),
                        file_hash: id(&data["file_hash"]),
                    })
                })
            } else {
                None
            };
            // A recording is converted by the platform, whatever address it has.
            let reference = id(&data["url"])
                .filter(|url| match kind {
                    "file" => true,
                    "record" => false,
                    _ => crate::media::is_address(url),
                })
                .or_else(|| id(&data["file"]))
                .or_else(|| id(&data["file_id"]))
                .or_else(|| id(&data["url"]))
                .ok_or("media lacks reference")?;
            Segment::Media {
                kind: kind.into(),
                reference,
                onebot,
                sticker: (kind == "image").then(|| sticker(data)).flatten(),
                name: id(&data["name"]).or_else(|| id(&data["filename"])),
            }
        }
        Some(kind) => Segment::Opaque {
            kind: kind.into(),
            card: (kind == "json")
                .then(|| super::card::read(&data["data"]))
                .flatten()
                .map(Box::new),
        },
        None => return Ok(None),
    };
    let name = id(&data["name"]).or_else(|| id(&data["filename"]));
    Ok(Some((segment, name)))
}

async fn segments(inner: &Inner, raw: &Value) -> Result<Vec<Named>> {
    if let Some(text) = raw.as_str() {
        // String-form CQ-style text has no independently observed native mention segment.
        return Ok(vec![(Segment::Text { text: text.into() }, None)]);
    }
    let mut segments = Vec::new();
    for (index, item) in raw
        .as_array()
        .ok_or("missing OneBot segment list")?
        .iter()
        .enumerate()
    {
        let Some(mut found) = segment(index, item)? else {
            continue;
        };
        if let Segment::Mention {
            account: whose,
            native: Some(native),
            ..
        } = &mut found.0
        {
            *whose = account(inner, native, native != "all").await?;
        }
        segments.push(found);
    }
    Ok(segments)
}

/// An image the platform marked as a sticker: by its emoji or package, or by its sub_type. Blank and "0" are how some
/// gateways write that it has neither.
fn sticker(data: &Value) -> Option<admit::Sticker> {
    let named = |key: &str| match &data[key] {
        Value::String(value) => !matches!(value.trim(), "" | "0"),
        Value::Number(value) => value.as_f64() != Some(0.0),
        _ => false,
    };
    let kind = match &data["sub_type"] {
        Value::String(value) => value.to_lowercase(),
        Value::Number(value) => value.to_string(),
        _ => String::new(),
    };
    let marked = data["is_sticker"] == true
        || named("emoji_id")
        || named("emoji_package_id")
        || matches!(
            kind.as_str(),
            "1" | "2" | "emoji" | "market_face" | "marketface" | "sticker" | "meme"
        );
    marked.then(|| admit::Sticker {
        summary: data["summary"]
            .as_str()
            .unwrap_or_default()
            .trim()
            .chars()
            .take(200)
            .collect(),
    })
}

/// A rename notice names a known group of this connection's namespace. It is no message: it opens no
/// turn, creates no account for its operator, and an unchanged name never takes the writer.
async fn renamed(inner: &Inner, packet: &Value) -> Result<()> {
    let (Some(native), Some(raw)) = (number(&packet["group_id"]), packet["name_new"].as_str())
    else {
        return Ok(());
    };
    let name = space_name::clean(raw);
    if name.is_empty() {
        return Ok(());
    }
    let group = Group {
        namespace: inner.namespace.clone(),
        native,
    };
    let stale = {
        let mut reader = inner.store.readers().acquire().await?;
        space_name::stale(&mut reader, &group, &name).await?
    };
    if stale.is_some() {
        inner
            .store
            .write(Mutation::RenameGroup(group, name))
            .await?;
    }
    Ok(())
}

/// Whether IGNORED_BOT_USERS names the sender. Nothing of theirs is stored, and no command runs.
pub(super) fn ignored(packet: &Value) -> bool {
    user(&packet["user_id"]).is_some_and(|user| crate::settings::get().conversation.ignores(&user))
}

/// The receipt of admission, or None for what this gateway leaves out.
/// `live`: it has just arrived, and was not fetched from the history of a conversation.
pub(super) async fn receive(
    inner: &Inner,
    bot: &str,
    packet: &Value,
    live: bool,
) -> Result<Option<Value>> {
    if packet["post_type"] == "notice"
        && packet["notice_type"] == "notify"
        && packet["sub_type"] == "group_name"
    {
        return renamed(inner, packet).await.map(|()| None);
    }
    let (kind, group) = match (
        packet["post_type"].as_str(),
        packet["message_type"].as_str(),
        packet["notice_type"].as_str(),
    ) {
        (Some("message"), Some("group"), _) => (Kind::Message, true),
        (Some("message"), Some("private"), _) => (Kind::Message, false),
        (Some("message_sent"), Some(scope), _) => (Kind::Echo, scope == "group"),
        (Some("notice"), _, Some("group_recall")) => (Kind::Recall, true),
        (Some("notice"), _, Some("friend_recall")) => (Kind::Recall, false),
        _ => return Ok(None),
    };
    if kind != Kind::Echo && ignored(packet) {
        return Ok(None);
    }
    // A Bot whose account is paused or no longer Yuki's hears nothing, and stays connected.
    if kind == Kind::Message {
        let mut reader = inner.store.readers().acquire().await?;
        if !crate::ingress::group_recovery::receives(&mut reader, &inner.stage(bot)).await? {
            return Ok(None);
        }
    }
    // The group is keyed by its number in one spelling from here on: route, policy and frame.
    let group_id = if group {
        Some(number(&packet["group_id"]).ok_or("missing native group")?)
    } else {
        None
    };
    let recovered = if let Some(g) = &group_id {
        let mut reader = inner.store.readers().acquire().await?;
        crate::ingress::group_recovery::route(&mut reader, &inner.namespace, g).await?
    } else {
        None
    };
    if let Some(g) = &group_id {
        if let Some((pin, _, enabled)) = &recovered {
            let routed = match pin {
                Some(stage) => *stage == inner.stage(bot),
                None => inner.groups.contains_key(g),
            };
            let mut reader = inner.store.readers().acquire().await?;
            if !enabled || !routed || takeover::paused(&mut reader, &inner.namespace, g).await? {
                return Ok(None);
            }
        } else if !inner.groups.contains_key(g)
            || matches!(inner.groups.get(g), Some(GroupPolicy::Paused))
        {
            return Ok(None);
        }
    }
    let topic = id(&packet["topic_id"]);
    let shared = inner.shared.as_ref().filter(|s| {
        group_id.as_ref() == Some(&s.space) && s.topic == topic && s.receivers.contains(bot)
    });
    let pinned = recovered.as_ref().is_some_and(|(pin, _, _)| pin.is_some());
    if group && !pinned && shared.is_none() && bot != inner.designated {
        return Ok(None);
    }
    let native = id(&packet["message_id"]).ok_or("no stable native message reference")?;
    let key = if let Some(s) = shared {
        id(&packet[&s.sequence]).ok_or("verified group sequence missing")?
    } else {
        native.clone()
    };
    let source = match kind {
        Kind::Message => key,
        Kind::Echo => format!("echo:{key}"),
        Kind::Recall => format!("recall:{key}"),
        _ => unreachable!(),
    };
    let human = user(&packet["user_id"]).ok_or("missing native sender")?;
    let actor = account(inner, &human, true)
        .await?
        .ok_or("unknown sender account")?;
    let (mut parts, names): (Vec<Segment>, Vec<Option<String>>) = if kind == Kind::Recall {
        (Vec::new(), Vec::new())
    } else {
        segments(inner, &packet["message"])
            .await?
            .into_iter()
            .unzip()
    };
    let text = super::projection::render(
        &mut parts,
        &names,
        &inner.bots.keys().map(String::as_str).collect(),
    );
    // A message that carries nothing is no message, as upstream has it.
    if kind == Kind::Message
        && text.trim().is_empty()
        && !parts.iter().any(|part| {
            matches!(
                part,
                Segment::Media { .. } | Segment::Opaque { .. } | Segment::Reply { .. }
            )
        })
    {
        return Ok(None);
    }
    let targets: HashSet<_> = parts
        .iter()
        .filter_map(|part| match part {
            Segment::Mention {
                native: Some(target),
                ..
            } if inner.bots.contains_key(target) => Some(target.clone()),
            _ => None,
        })
        .collect();
    let mentioned = !targets.is_empty();
    // Ambiguous multi-target input has no implicit send route.
    let route = if !group || targets.is_empty() {
        Some(bot.into())
    } else if targets.len() == 1 {
        targets.into_iter().next()
    } else {
        None
    };
    let now = i64::try_from(SystemTime::now().duration_since(UNIX_EPOCH)?.as_millis())?;
    let occurred = packet["time"]
        .as_i64()
        .and_then(|sec| sec.checked_mul(1000));
    // A name that is not text is no name, and only a message observes one.
    let group_name = packet["group_name"]
        .as_str()
        .filter(|_| group && kind != Kind::Recall)
        .map(str::to_owned);
    let message = kind == Kind::Message;
    let frame = Frame {
        source,
        native_id: Some(native),
        account: actor,
        bot_stage: inner.stage(bot),
        space: group_id
            .as_ref()
            .map(|id| json!(["qq", inner.namespace, id]).to_string()),
        topic,
        occurred,
        observed: now,
        kind,
        segments: parts,
        sender: Some(Sender {
            nickname: packet["sender"]["nickname"].as_str().map(str::to_owned),
            card: packet["sender"]["card"].as_str().map(str::to_owned),
        }),
        answer_work_id: None,
        reply_bot: route,
        text: Some(text),
        group_name,
    };
    // Outside an open group only what is said to the Bot is answered, as upstream decides it, and a plugin's
    // command or what this person confirms (`services/processor.py`, `direct_triggered` and `agreed`).
    let own = frame.space.as_deref();
    let chat = &crate::settings::stored::of_group(own).conversation;
    let accept = match group_id.as_ref().and_then(|id| inner.groups.get(id)) {
        _ if packet["sender"]["is_bot"] == true => false,
        None if !group => true,
        Some(GroupPolicy::Observe) => false,
        Some(GroupPolicy::Open) if chat.auto_reply => true,
        _ if mentioned || super::quote::ours(packet) => true,
        _ => {
            let mut reader = inner.store.readers().acquire().await?;
            addressed::is(&mut reader, &frame).await?
                || message && reading::triggers(&mut reader, &frame).await?
        }
    };
    // Upstream's OBSERVE_ENABLED_GROUPS=false: what nobody addressed to the Bot is not kept.
    if group && message && !accept && !crate::settings::get().qq.observes {
        return Ok(None);
    }
    if message && admit::paused(&mut *inner.store.readers().acquire().await?, &frame).await? {
        // It is not recorded, so a history would show it again and again.
        if live && !group && packet["sender"]["is_bot"] != true {
            super::joining::paused(inner, bot, &frame).await?;
        }
        return Ok(None);
    }
    if inner.adopted && message {
        super::adopt::meet(
            inner,
            &frame.account,
            packet,
            occurred.unwrap_or(now).min(now),
        )
        .await?;
    }
    // Another Bot may have taken the group over since its route was read.
    let heard = group_id
        .filter(|_| shared.is_none())
        .map(|group| (inner.namespace.clone(), group));
    let image = shared.map(|s| s.image.clone());
    match admit::record_scoped(&inner.store, frame, accept, image, heard).await {
        Err(error) if error.is::<crate::ingress::group_recovery::Closed>() => Ok(None),
        recorded => recorded.map(Some),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_photo_with_a_blank_or_zero_emoji_is_no_sticker() {
        for none in [
            json!(""),
            json!(" "),
            json!("0"),
            json!(" 0 "),
            json!(0),
            Value::Null,
        ] {
            let photo = json!({"file":"p","sub_type":0,"emoji_id":none,"emoji_package_id":none});
            assert!(sticker(&photo).is_none(), "{photo}");
        }
        assert!(sticker(&json!({"emoji_id":"native"})).is_some());
        assert!(sticker(&json!({"emoji_package_id":231})).is_some());
        assert!(sticker(&json!({"sub_type":1,"emoji_id":"0"})).is_some());
    }
}
