use crate::{
    Result,
    ingress::admit::{Frame, Segment},
    media::handles,
};
use chrono::{DateTime, Utc};
use regex::Regex;
use sqlx::{Row, SqliteConnection};
use std::{collections::HashSet, sync::LazyLock};
static CONTROL: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\p{C}").expect("Unicode category C"));
fn name(text: &str) -> String {
    let filtered = CONTROL.replace_all(text, "");
    filtered
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(128)
        .collect::<String>()
        .trim_end()
        .to_string()
}
/// A stored time in the zone conversations are shown in.
pub(crate) fn local(ms: i64, zone: &str) -> Result<DateTime<chrono_tz::Tz>> {
    Ok(DateTime::<Utc>::from_timestamp_millis(ms)
        .ok_or("event time outside supported range")?
        .with_timezone(&zone.parse::<chrono_tz::Tz>()?))
}
const FORWARD: &str = "[含合併轉發]";
pub async fn line(conn: &mut SqliteConnection, id: i64, zone: &str) -> Result<String> {
    line_with_audio(conn, id, zone, false, None).await
}

async fn line_with_audio(
    conn: &mut SqliteConnection,
    id: i64,
    zone: &str,
    pending: bool,
    execution: Option<&str>,
) -> Result<String> {
    let row=sqlx::query("SELECT e.envelope,e.raw_actor,e.actor_stage,e.occurred_at,e.entry_id,e.bot_stage FROM events e WHERE e.id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)").bind(id).fetch_one(&mut *conn).await?;
    let frame: Frame = serde_json::from_str(row.try_get("envelope")?)?;
    // Without a person it is another of Yuki's own accounts: hers, under her current name.
    let person: Option<String> = row.try_get("raw_actor")?;
    let sender = match &person {
        Some(person) => format!("person:{person}"),
        None => format!("presence:{}", row.try_get::<&str, _>("actor_stage")?),
    };
    let display = frame
        .sender
        .as_ref()
        .and_then(|s| {
            s.card
                .as_deref()
                .filter(|s| !s.trim().is_empty())
                .or(s.nickname.as_deref())
        })
        .map(name)
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "成员".into());
    let display = match person {
        Some(_) => display,
        None => current_name(conn).await?,
    };
    let mut fields = vec![format!("#{id}")];
    // A native locator is a transport detail. Only the immutable link resolved
    // when this event arrived can contribute to the current conversation.
    let mut quote = None;
    if let Some(snapshot) = frame.segments.iter().find_map(|s| {
        if let Segment::Reply { snapshot, .. } = s {
            Some(snapshot)
        } else {
            None
        }
    }) {
        let target = sqlx::query(
            "SELECT l.state,t.id,t.envelope,(SELECT o.body FROM personal_live_deliveries o WHERE o.event=t.id) AS sent
            FROM event_reply_links l JOIN events source ON source.id=l.event
            LEFT JOIN events t ON t.id=l.target AND t.entry_id=source.entry_id
             AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=t.id)
             AND (json_extract(t.envelope,'$.kind')!='delivery' OR EXISTS(SELECT 1 FROM personal_live_deliveries o WHERE o.event=t.id))
            WHERE l.event=?",
        )
        .bind(id)
        .fetch_optional(&mut *conn)
        .await?;
        if let Some(row) = target.as_ref()
            && let Some(target_id) = row.try_get::<Option<i64>, _>("id")?
        {
            let envelope: &str = row.try_get("envelope")?;
            let raw: serde_json::Value = serde_json::from_str(envelope)?;
            // Only the target's own ID, as upstream: who wrote it is read_chat's to say, and a name here
            // would stay in frozen text after that person is gone.
            fields.push(format!("回复:#{target_id}"));
            if let Some(exec) = execution {
                sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
                    .bind(exec)
                    .bind(target_id)
                    .execute(&mut *conn)
                    .await?;
                // References are resolved by media_handles. Never render raw attachment URLs.
                let segments:Vec<_>=raw["segments"].as_array().into_iter().flatten().map(|part|{
                    serde_json::json!({"type":part["type"],"text":part["text"],"label":part["label"],"kind":part["kind"]})
                }).collect();
                // What Yuki sent and no platform echoed has its words with the send.
                let text = match row.try_get::<Option<&str>, _>("sent")? {
                    Some(body) if raw["kind"] == "delivery" => crate::history::outbound_text(body)?,
                    _ => shown_text(conn, target_id, envelope).await?,
                };
                quote =
                    Some(serde_json::json!({"event":target_id,"text":text,"segments":segments}));
            }
        } else if target
            .as_ref()
            .is_none_or(|r| r.get::<&str, _>("state") != "linked")
        {
            // Upstream `_reply_field`: the message quoted was never stored here. One stored and since
            // erased leaves no reply behind.
            fields.push("回复:账本外消息".into());
            if execution.is_some()
                && let Some(snapshot) = snapshot
                // Its words are gone when whoever wrote them was forgotten.
                && !(snapshot.text.is_empty()
                    && snapshot.segments.is_empty()
                    && snapshot.attachments.is_empty())
                && target
                    .as_ref()
                    .is_some_and(|r| r.get::<&str, _>("state") == "external")
            {
                let mut shown = serde_json::to_value(snapshot)?;
                // The attachments below have them, without where they are read from; who wrote it is not said.
                if let Some(shown) = shown.as_object_mut() {
                    shown.remove("media");
                    shown.remove("author");
                }
                quote = Some(shown);
            }
        }
    }
    let envelope: String = row.try_get("envelope")?;
    let mut text = crate::runtime::main::event_text(&envelope)?;
    let mut mentions = Vec::new();
    if frame
        .segments
        .iter()
        .any(|s| matches!(s, Segment::Mention { .. }))
    {
        let character = current_name(conn).await?;
        let owned = own_mentions(conn, id).await?;
        for (position, part) in frame.segments.iter().enumerate() {
            let Segment::Mention {
                account,
                native,
                label,
                ..
            } = part
            else {
                continue;
            };
            let own = account
                .as_ref()
                .is_some_and(|a| owned.contains(&(position as i64, a.clone())));
            let shown = name(label);
            let label = match (own, shown.is_empty()) {
                (true, false) if shown != character => format!("{character}(显示为{shown})"),
                (true, _) => character.clone(),
                (false, false) => shown,
                (false, true) if native.as_deref() == Some("all") => "全体成员".into(),
                (false, true) => "未识别成员".into(),
            };
            mentions.push(match account {
                Some(a) => format!("{label}/@{{account:{a}}}"),
                None => label,
            });
        }
        text = render(
            &text,
            &mention_places(conn, id, &envelope).await?,
            &character,
        );
    }
    // Upstream `event_content`: a forward is said to be there, unopened.
    if frame
        .segments
        .iter()
        .any(|s| matches!(s, Segment::Media { kind, .. } if kind == "forward"))
        && !text.contains(FORWARD)
    {
        text = format!("{text}\n{FORWARD}").trim().to_owned();
    }
    if !mentions.is_empty() {
        fields.push(format!("提及:{}", mentions.join(",")));
    }
    let attachments = crate::media::display(conn, id).await?;
    if !attachments.is_empty() {
        fields.push(format!("附件:{}", serde_json::to_string(&attachments)?));
    }
    let clock = match row.try_get::<Option<i64>, _>("occurred_at")? {
        Some(ms) => local(ms, zone)?.format("%H:%M:%S｜").to_string(),
        None => String::new(),
    };
    let mut rendered = format!("[{clock}{display}|{sender}]\n{}>{text}", fields.join("|"));
    if let Some(quote) = quote {
        rendered.push_str(&format!("\n引用消息（仅作上下文） {quote}"));
    }
    if !frame.segments.iter().any(|segment| match segment {
        Segment::Media { kind, .. } => matches!(kind.as_str(), "audio" | "record"),
        Segment::Reply {
            snapshot: Some(quoted),
            ..
        } => quoted
            .media
            .iter()
            .any(|item| matches!(item.kind.as_str(), "audio" | "record")),
        _ => false,
    }) {
        return Ok(rendered);
    }
    rendered.push_str(&spoken(conn, id, pending).await?);
    Ok(rendered)
}
/// What a message holds beside its text, for a Work it is handed over to: its attachments and what was said in them.
pub(crate) async fn beside(conn: &mut SqliteConnection, id: i64) -> Result<String> {
    let mut found = String::new();
    let attachments = crate::media::display(conn, id).await?;
    if !attachments.is_empty() {
        found = format!("\n附件:{}", serde_json::to_string(&attachments)?);
    }
    found.push_str(&spoken(conn, id, false).await?);
    Ok(found)
}
/// The transcripts of a message's recordings, a line each.
async fn spoken(conn: &mut SqliteConnection, id: i64, pending: bool) -> Result<String> {
    let mut rendered = String::new();
    let audio: Vec<(i64, Option<String>)> = sqlx::query_as(
        "SELECT s.segment,t.text FROM media_sources s LEFT JOIN history_transcripts t
         ON t.source=s.event AND t.segment=s.segment WHERE s.event=?
         AND s.kind IN('audio','record') AND (t.text IS NOT NULL OR ?2) ORDER BY s.segment",
    )
    .bind(id)
    .bind(pending)
    .fetch_all(conn)
    .await?;
    for (segment, transcript) in audio {
        let content = match transcript {
            Some(text) => {
                // Reader 58 and earlier admitted operator transcripts without
                // the processor's size bound. Keep their history record intact.
                let mut end = text.len().min(32768);
                while !text.is_char_boundary(end) {
                    end -= 1;
                }
                let mut result = serde_json::json!({
                    "source_event":id,"segment_index":segment,"text":&text[..end],
                });
                if end < text.len() {
                    result["truncated"] = serde_json::Value::Bool(true);
                }
                result
            }
            None => {
                serde_json::json!({"source_event":id,"segment_index":segment,"state":"not_ready"})
            }
        };
        rendered.push_str(&format!("\n语音转写（原附件内容） {content}"));
    }
    Ok(rendered)
}
/// The mentions in an event that name Yuki herself, by segment and account.
async fn own_mentions(conn: &mut SqliteConnection, id: i64) -> Result<HashSet<(i64, String)>> {
    // Use the Assignment admitted with the original event. The live QQ bot list can change.
    Ok(sqlx::query_as(
        "SELECT json_extract(m.value,'$.position'), a.id FROM events e, json_each(e.mentions) m
         JOIN assignments s ON s.id=json_extract(m.value,'$.assignment') AND s.kind='self'
         JOIN accounts a ON a.id=s.account_id AND a.id=json_extract(m.value,'$.account')
           AND (a.native=json_extract(m.value,'$.native')
             OR a.platform='qq' AND ltrim(a.native,'0')=ltrim(json_extract(m.value,'$.native'),'0'))
         WHERE e.id=?",
    )
    .bind(id)
    .fetch_all(conn)
    .await?
    .into_iter()
    .collect())
}
/// SQL: whether the event this expression names was a command, a confirmation, an answer to a question or refused by a limit, and so no
/// part of a conversation. What a person types there may be a key or a code.
pub(crate) fn command(event: &str) -> String {
    let tables = [
        "main_controls",
        "host_command_events",
        "memory_command_events",
        "compact_manual",
        "work_explicit_answers",
        "work_wait_routed",
        "limited_inputs",
    ];
    let one = |table: &str| format!("EXISTS(SELECT 1 FROM {table} k WHERE k.event={event})");
    format!("({})", tables.map(one).join(" OR "))
}

/// What Yuki is called now, which is how she reads every mention of herself.
pub(crate) async fn current_name(conn: &mut SqliteConnection) -> Result<String> {
    Ok(crate::operator::domain::character_name(conn)
        .await?
        .map(|character| name(&character))
        .filter(|character| !character.is_empty())
        .unwrap_or_else(|| "Agent".into()))
}
/// A message's text as the model reads it: each mention under the name of who it names. A quote may be
/// taken from here as well as from the stored text.
pub(crate) async fn shown_text(
    conn: &mut SqliteConnection,
    id: i64,
    envelope: &str,
) -> Result<String> {
    let text = crate::runtime::main::event_text(envelope)?;
    let places = mention_places(conn, id, envelope).await?;
    if places.is_empty() {
        return Ok(text);
    }
    Ok(render(&text, &places, &current_name(conn).await?))
}
/// Whether a quote is of the message as the model reads it, or as it read it before Yuki's own mention had
/// her name: "@Agent", with everybody else's as the gateway wrote it.
pub(crate) async fn reads(
    conn: &mut SqliteConnection,
    id: i64,
    envelope: &str,
    quote: &str,
) -> Result<bool> {
    if shown_text(conn, id, envelope).await?.contains(quote) {
        return Ok(true);
    }
    let mut places = mention_places(conn, id, envelope).await?;
    places.retain(|place| place.own);
    let text = crate::runtime::main::event_text(envelope)?;
    Ok(render(&text, &places, "Agent").contains(quote))
}
/// Where a message's text names Yuki herself, in Unicode scalars.
pub(crate) async fn own_spans(
    conn: &mut SqliteConnection,
    id: i64,
    envelope: &str,
) -> Result<Vec<(usize, usize)>> {
    Ok(mention_places(conn, id, envelope)
        .await?
        .into_iter()
        .filter_map(|place| place.own.then_some((place.start, place.end)))
        .collect())
}
/// Where a message's text has a mention, in Unicode scalars.
struct Place {
    start: usize,
    end: usize,
    /// It names Yuki herself.
    own: bool,
    /// What the message called its target, if anything.
    label: String,
}
async fn mention_places(
    conn: &mut SqliteConnection,
    id: i64,
    envelope: &str,
) -> Result<Vec<Place>> {
    let frame: Frame = serde_json::from_str(envelope)?;
    let owned = own_mentions(conn, id).await?;
    Ok(frame
        .segments
        .iter()
        .enumerate()
        .filter_map(|(position, part)| match part {
            Segment::Mention {
                account,
                label,
                span: Some(span),
                ..
            } if span.segment == position => Some(Place {
                start: span.start,
                end: span.end,
                own: account
                    .as_ref()
                    .is_some_and(|a| owned.contains(&(position as i64, a.clone()))),
                label: name(label),
            }),
            _ => None,
        })
        .collect())
}
// Span offsets refer to the sanitized source in Unicode scalars, never to labels
// or to a textual search for a marker (which may also occur in literal user text).
fn render(text: &str, places: &[Place], character: &str) -> String {
    let offsets: Vec<_> = text
        .char_indices()
        .map(|(i, _)| i)
        .chain(std::iter::once(text.len()))
        .collect();
    let mut output = String::with_capacity(text.len());
    let mut last = 0;
    for place in places {
        let (Some(&lo), Some(&hi)) = (offsets.get(place.start), offsets.get(place.end)) else {
            continue;
        };
        if lo < last || lo >= hi {
            continue;
        }
        let marker = &text[lo..hi];
        if !(marker.starts_with("[提及") && marker.ends_with(']')) {
            continue;
        }
        let shown = match (place.own, place.label.as_str()) {
            (true, _) => character,
            (false, "") if marker == "[提及Agent]" => "未识别成员",
            // Nobody's name is known here: the number the gateway wrote stays.
            (false, "") => continue,
            (false, label) => label,
        };
        output.push_str(&text[last..lo]);
        output.push('@');
        output.push_str(shown);
        last = hi;
    }
    output.push_str(&text[last..]);
    output
}
/// Upstream `_attachment_metadata`: the files of a turn's own message and of the one it answers, by the numbers
/// view_file takes. Only the turn itself reads it; the line history keeps goes without.
async fn index(conn: &mut SqliteConnection, id: i64) -> Result<String> {
    let rows = sqlx::query(
        "SELECT h.slot,s.kind,s.digest,t.platform,s.mime AS seen,f.name AS named,e.entry_id,
           coalesce(f.mime,s.mime) AS mime,coalesce(f.size,b.size) AS size,coalesce(t.summary,f.summary) AS summary,
           CASE WHEN t.event IS NOT NULL THEN 1 WHEN f.event IS NOT NULL THEN f.sticker
             WHEN s.kind='image' AND a.platform='qq' AND s.segment<json_array_length(e.envelope,'$.segments') THEN 0 END AS sticker,
           CASE WHEN s.state='unprepared' THEN 'uncached' WHEN s.state='expired' OR s.expires<=unixepoch('subsec')*1000
             THEN 'expired' ELSE s.state END AS cache,
           json_extract(e.envelope,'$.segments['||s.segment||'].name') AS name,
           EXISTS(SELECT 1 FROM own_media_handles o WHERE o.event=h.event AND o.slot=h.slot) AS own,
           s.segment>=json_array_length(e.envelope,'$.segments') AS observed,
           coalesce((SELECT original FROM media_edits WHERE event=h.source),h.source) AS target,
           (SELECT o.slot FROM own_media_handles o WHERE o.source=h.source AND o.source_slot=h.source_slot
             AND o.event=coalesce((SELECT original FROM media_edits WHERE event=h.source),h.source)) AS number
         FROM media_handles h JOIN media_sources s ON s.event=h.source AND s.slot=h.source_slot
         JOIN events e ON e.id=s.event JOIN assignments bot ON bot.id=s.stage JOIN accounts a ON a.id=bot.account_id
         LEFT JOIN media_objects b ON b.digest=s.digest
         LEFT JOIN media_facts f ON f.event=s.event AND f.slot=s.slot
         LEFT JOIN sticker_sources t ON t.event=s.event AND t.slot=s.slot
         WHERE h.event=? AND s.state!='erased'
           AND NOT EXISTS(SELECT 1 FROM forward_media f WHERE f.event=h.source AND f.slot=h.source_slot)
           AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=h.source) ORDER BY own DESC,h.slot",
    )
    .bind(id)
    .fetch_all(conn)
    .await?;
    let mut found = Vec::new();
    for row in rows {
        let (own, observed): (bool, bool) = (row.try_get("own")?, row.try_get("observed")?);
        let name: Option<&str> = match row.try_get("name")? {
            Some(name) => Some(name),
            None => row.try_get("named")?,
        };
        let name = name.unwrap_or_default().replace('\\', "/");
        let slot: i64 = row.try_get("slot")?;
        // By the number view_file takes: what another message has is by that message's own.
        let (event, slot) = match (own || observed, row.try_get::<Option<i64>, _>("number")?) {
            (false, Some(number)) => (row.try_get("target")?, number),
            _ => (id, slot),
        };
        let cache: &str = row.try_get("cache")?;
        let directory = format!(
            "{}{}/{event}/",
            handles::CACHE,
            row.try_get::<&str, _>("entry_id")?
        );
        let mut item = serde_json::json!({
            "source":if own { "current" } else { "reply" },"event_id":event,"attachment":slot,
            "kind":row.try_get::<&str, _>("kind")?,
            "filename":name.rsplit('/').next().unwrap_or_default(),
            "cache_status":cache,"cache_directory":&directory,
        });
        // Read from the platform with the quote: the quoted message itself was never stored.
        if observed {
            item["origin"] = "reply_observed".into();
        }
        if let Some(mime) = row.try_get::<Option<&str>, _>("mime")? {
            item["mime_type"] = mime.into();
        }
        if let Some(size) = row.try_get::<Option<i64>, _>("size")? {
            item["file_size"] = size.into();
        }
        if let Some(sticker) = row.try_get::<Option<bool>, _>("sticker")? {
            item["is_sticker"] = sticker.into();
        }
        if let Some(summary) = row.try_get::<Option<&str>, _>("summary")?
            && !summary.is_empty()
        {
            item["summary"] = summary.into();
        }
        if let Some(digest) = row.try_get::<Option<&str>, _>("digest")? {
            if own && let Some(platform) = row.try_get::<Option<&str>, _>("platform")? {
                item["sticker_index_candidate"] = handles::sticker_index(platform, digest).into();
            }
            if cache == "cached" {
                let mime: Option<&str> = row.try_get("seen")?;
                let file = handles::cache_name(slot, digest, mime.unwrap_or_default());
                item["cache_path"] = format!("{directory}{file}").into();
            }
        }
        found.push(item);
    }
    if found.is_empty() {
        return Ok(String::new());
    }
    Ok(format!(
        "\n[本轮附件索引]\n{}",
        serde_json::to_string(&found)?
    ))
}
/// Whether a recording of a message has no transcript.
async fn unheard(conn: &mut SqliteConnection, id: i64) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM media_sources s WHERE s.event=? AND s.kind IN('audio','record')
           AND s.state!='erased' AND NOT EXISTS(SELECT 1 FROM history_transcripts t
             WHERE t.source=s.event AND t.segment=s.segment))",
    )
    .bind(id)
    .fetch_one(conn)
    .await?)
}
pub async fn trigger(
    conn: &mut SqliteConnection,
    execution: &str,
    events: &[i64],
    zone: &str,
    audio: Option<&crate::runtime::main::audio::Unheard>,
) -> Result<String> {
    let Some(first) = events.first() else {
        return Ok(String::new());
    };
    let (kind,platform):(String,String)=sqlx::query_as("SELECT d.scope,a.platform FROM events e JOIN entries d ON d.id=e.entry_id JOIN accounts a ON a.id=e.account_id WHERE e.id=?").bind(first).fetch_one(&mut *conn).await?;
    let scene = if kind == "group" { "群聊" } else { "私聊" };
    let mut rendered = Vec::new();
    for id in events {
        let mut line = line_with_audio(
            conn,
            *id,
            zone,
            audio.is_some_and(|a| a.contains_key(id)),
            Some(execution),
        )
        .await?;
        line.push_str(&index(conn, *id).await?);
        if unheard(conn, *id).await? {
            let reason = audio.map_or("disabled", |a| a.get(id).copied().unwrap_or_default());
            line.push_str(&format!(
                "\n[部分语音未识别：{}。 不得猜测未识别内容。]",
                crate::runtime::main::audio::unheard(reason)
            ));
        }
        rendered.push(line);
    }
    Ok(format!(
        "当前是{scene}。\n资料：{}\n\n{}",
        serde_json::json!({"platform":platform}),
        rendered.join("\n")
    ))
}

#[cfg(test)]
mod mention_render_tests {
    use super::{Place, render};

    fn place(start: usize, end: usize, own: bool, label: &str) -> Place {
        Place {
            start,
            end,
            own,
            label: label.into(),
        }
    }

    fn marked(text: &str, marker: &str) -> Vec<(usize, usize)> {
        text.match_indices(marker)
            .map(|(byte, _)| {
                (
                    text[..byte].chars().count(),
                    text[..byte + marker.len()].chars().count(),
                )
            })
            .collect()
    }

    #[test]
    fn only_proved_native_ranges_can_change_literal_agent_markers() {
        let text = "猫[提及Agent] / [提及Agent] 😸[提及Agent]";
        let ranges = marked(text, "[提及Agent]");
        assert_eq!(
            render(
                text,
                &[
                    place(ranges[1].0, ranges[1].1, true, ""),
                    place(ranges[2].0, ranges[2].1, false, ""),
                    place(0, usize::MAX, true, "")
                ],
                "Agent"
            ),
            "猫[提及Agent] / @Agent 😸@未识别成员"
        );
        assert_eq!(render(text, &[place(0, 3, true, "")], "Agent"), text);
    }

    #[test]
    fn a_member_is_read_by_the_name_the_message_gave() {
        let text = "[提及7] 和 [提及7]，[提及Agent]";
        let (members, own) = (marked(text, "[提及7]"), marked(text, "[提及Agent]"));
        let places = [
            place(members[0].0, members[0].1, false, "Agent"),
            place(members[1].0, members[1].1, false, ""),
            place(own[0].0, own[0].1, true, "Agent"),
        ];
        assert_eq!(render(text, &places, "Yuki"), "@Agent 和 [提及7]，@Yuki");
    }
}
