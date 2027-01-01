//! Bound carried tool observations before compaction and again after a prefix rebuild.
//! The wire header survives protocol replay. Ordinary input images are never evicted.
use super::protocol_objects::key;
use crate::{Result, model::wire::Protocol, runtime::main::Config};
use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};

const PREFIX: &str = "[Host 工具媒体观察：call_id=";
const TAIL: &str = "像素来自 Agent 已选且获准读取的资料，属于工具结果。]";
const NOTE: &str = "\n[Host：这条观察的图像未随本次请求发送（较新的图像已用满本次请求的图像帧数或字节上限）；需要时用上面的 media_artifact_handle 调 read_result 重读，或用 path／artifact_id／event_id 调 view_file 重看。]";

/// Upstream's words for a picture whose source is no longer what was looked at (llm/request_media.py).
fn withheld(reason: &str) -> String {
    format!(
        "\n[Host：这条观察的来源已变化、删除或当前无法核验（{reason}），原图像不再随请求发送；它只说明当时看到的内容。需要现在的文件时重新 view_file。]"
    )
}
fn parts(p: Protocol) -> &'static str {
    if p.is_gemini() { "parts" } else { "content" }
}
/// What an observation is known by: a service may give one call ID twice, and never one operation.
pub(crate) fn identity(call: &str, operation: &str) -> String {
    format!("{PREFIX}{call}；operation={operation}；")
}
/// What a turn of the logical request says of its pictures when a tool made them. No hop sends it.
const MADE: &str = "tool_made";
/// Marks the turns that show what `operations` made. A device's file and a drawing read like Yuki's own files in
/// their title, and a hop that asks for no resolution leaves no hint on them.
pub(crate) fn mark(turns: &mut [Value], operations: &[String]) {
    for turn in turns {
        let shown = turn["content"][0]["text"].as_str().is_some_and(|title| {
            title.starts_with(PREFIX)
                && operations
                    .iter()
                    .any(|operation| title.contains(&format!("；operation={operation}；")))
        });
        if shown {
            turn[MADE] = json!(true);
        }
    }
}
/// Takes that mark off a turn that is about to be sent.
pub(crate) fn unmark(turn: &mut Value) {
    if let Some(turn) = turn.as_object_mut() {
        turn.remove(MADE);
    }
}
/// Whether the pictures of a Chat turn were made by a tool: they are marked so, carry a hint of their profile, or are
/// read again as a tool's result.
pub(crate) fn made(turn: &Value) -> bool {
    if turn[MADE] == true {
        return true;
    }
    turn["content"].as_array().is_some_and(|parts| {
        parts.first().is_some_and(|title| {
            title["text"].as_str().is_some_and(|title| {
                title.starts_with(PREFIX)
                    && (title.contains("；media_artifact_handle=")
                        || parts
                            .iter()
                            .any(|part| part["image_url"]["detail"].is_string()))
            })
        })
    })
}
/// The title of an observation. `references` are what its pictures are read again by.
pub(crate) fn header(call: &str, operation: &str, references: &[String]) -> String {
    let mut title = identity(call, operation);
    for reference in references {
        title.push_str(reference);
        title.push('；');
    }
    title + TAIL
}
/// An observation whose picture changed before any request carried it.
pub(crate) fn append_withheld(
    p: Protocol,
    body: &mut Value,
    title: &str,
    reason: &str,
) -> Result<()> {
    push(p, body, &(title.to_owned() + &withheld(reason)), vec![])
}
pub(crate) fn append(p: Protocol, body: &mut Value, title: &str, images: Vec<Value>) -> Result<()> {
    if images.is_empty() {
        return Ok(());
    }
    push(p, body, title, images)
}
fn push(p: Protocol, body: &mut Value, title: &str, images: Vec<Value>) -> Result<()> {
    let mut blocks = vec![if p.is_gemini() {
        json!({"text":title})
    } else if p.is_messages() || p.is_chat() {
        json!({"type":"text","text":title})
    } else {
        json!({"type":"input_text","text":title})
    }];
    blocks.extend(images);
    let turns = body[key(p)]
        .as_array_mut()
        .ok_or("original provider inputs missing")?;
    if p.is_messages()
        && let Some(message) = turns.last_mut().filter(|m| m["role"] == "user")
    {
        message["content"]
            .as_array_mut()
            .ok_or("missing observation blocks")?
            .extend(blocks);
    } else {
        let mut message = json!({"role":"user"});
        message[parts(p)] = Value::Array(blocks);
        turns.push(message);
    }
    Ok(())
}
fn bytes(p: Protocol, b: &Value) -> Option<usize> {
    if p.is_chat() && b["type"] == "image_url" {
        return Some(b["image_url"]["url"].as_str()?.len());
    }
    if !p.is_chat() && b["type"] == "input_image" {
        return Some(b["image_url"].as_str()?.len());
    }
    let (mime, data) = if p.is_gemini() {
        let inline = &b["inlineData"];
        (inline["mimeType"].as_str()?, inline["data"].as_str()?)
    } else if p.is_messages() && b["type"] == "image" {
        let source = &b["source"];
        (source["media_type"].as_str()?, source["data"].as_str()?)
    } else {
        return None;
    };
    mime.starts_with("image/")
        .then_some("data:;base64,".len() + mime.len() + data.len())
}
/// The part of an observation's title that `identity` made. One from before there were operations is all of it.
fn known(title: &str) -> &str {
    let end = title
        .split_once("；operation=")
        .and_then(|(head, rest)| Some(head.len() + "；operation=".len() + rest.find('；')?));
    end.map_or(title, |end| &title[..end + '；'.len_utf8()])
}
/// How many parts of a request hold these paid ones. An observation is itself with or without its pictures: they
/// make room for newer ones, or their source changed.
pub(crate) fn holding(p: Protocol, body: &[Value], paid: &[Value]) -> Option<usize> {
    let observation = |part: &Value| {
        let text = if p.is_messages() {
            &part["block"]["text"]
        } else {
            &part[parts(p)][0]["text"]
        };
        text.as_str()
            .filter(|text| part["role"] == "user" && text.starts_with(PREFIX))
            .map(|text| known(text).to_owned())
    };
    let picture = |part: &Value| p.is_messages() && bytes(p, &part["block"]).is_some();
    let (mut at, mut without) = (0, false);
    for part in paid {
        let here = body.get(at);
        if here == Some(part) {
            at += 1;
        } else if let Some(title) = observation(part)
            && here.and_then(&observation) == Some(title)
        {
            (at, without) = (at + 1, true);
            at += body[at..].iter().take_while(|part| picture(part)).count();
        } else if !(without && picture(part)) {
            return None;
        }
    }
    Some(at)
}
/// The operation an observation belongs to.
fn operation(title: &str) -> Option<&str> {
    let (_, rest) = title.strip_prefix(PREFIX)?.split_once("；operation=")?;
    Some(rest.split_once('；')?.0)
}
/// The operations whose pictures this body carries.
pub(crate) fn carried(p: Protocol, body: &Value) -> Vec<String> {
    let mut found = Vec::new();
    for turn in body[key(p)].as_array().into_iter().flatten() {
        let blocks = turn[parts(p)].as_array().map_or(&[][..], Vec::as_slice);
        for pair in blocks.windows(2) {
            if turn["role"] == "user"
                && bytes(p, &pair[1]).is_some()
                && let Some(operation) = pair[0]["text"].as_str().and_then(operation)
            {
                found.push(operation.to_owned());
            }
        }
    }
    found
}
/// Take the pictures of these operations out, each observation saying why.
pub(crate) fn withhold(p: Protocol, body: &mut Value, reasons: &HashMap<String, String>) {
    for turn in body[key(p)].as_array_mut().into_iter().flatten() {
        if turn["role"] != "user" {
            continue;
        }
        let Some(blocks) = turn[parts(p)].as_array_mut() else {
            continue;
        };
        let mut dropping = false;
        blocks.retain_mut(|block| {
            if dropping && bytes(p, block).is_some() {
                return false;
            }
            let reason = block["text"]
                .as_str()
                .and_then(operation)
                .and_then(|operation| reasons.get(operation));
            dropping = reason.is_some();
            if let Some(reason) = reason {
                let title = block["text"].as_str().unwrap_or_default();
                // One that says already why its picture is not here says it once.
                if title.ends_with(TAIL) {
                    block["text"] = Value::String(title.to_owned() + &withheld(reason));
                }
            }
            true
        });
    }
}
#[derive(Default)]
struct Cost {
    frames: usize,
    size: usize,
}
impl Cost {
    fn add(&mut self, other: &Self) {
        self.frames += other.frames;
        self.size += other.size;
    }
    fn fits(&self, room: &Self, share: usize) -> bool {
        self.frames <= room.frames / share && self.size <= room.size / share
    }
}
struct Group {
    turn: usize,
    first: usize,
    cost: Cost,
    title: String,
}

#[derive(Default)]
pub(crate) struct Window {
    pub(crate) fresh: HashSet<String>,
    removed: HashSet<String>,
}
impl Window {
    pub(crate) fn remember(&mut self, p: Protocol, body: &Value) {
        for turn in body[key(p)]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|t| t["role"] == "user")
        {
            for part in turn[parts(p)].as_array().into_iter().flatten() {
                if let Some(title) = part["text"]
                    .as_str()
                    .and_then(|text| text.strip_suffix(NOTE))
                    && title.starts_with(PREFIX)
                {
                    self.removed.insert(known(title).into());
                }
            }
        }
    }
    pub(crate) fn carry(&mut self, cfg: &Config, body: &mut Value) -> Result<bool> {
        self.fit(
            cfg.protocol,
            body,
            crate::settings::get()
                .context
                .frames
                .or(cfg.vision_max_frames_per_turn)
                .unwrap_or(32),
            cfg.media_max_bytes.unwrap_or(16_777_216),
        )
    }
    fn fit(&mut self, p: Protocol, body: &mut Value, frames: usize, size: usize) -> Result<bool> {
        let mut room = Cost {
            frames: if p.is_messages() {
                frames.min(20)
            } else {
                frames
            },
            size,
        };
        let turns = body[key(p)]
            .as_array_mut()
            .ok_or("missing original native messages")?;
        let mut groups = Vec::new();
        let mut total = Cost::default();
        for (turn, m) in turns.iter().enumerate() {
            let Some(blocks) = m[parts(p)].as_array() else {
                continue;
            };
            let mut at = 0;
            while at < blocks.len() {
                let first = at;
                let part = &blocks[at];
                at += 1;
                if m["role"] == "user"
                    && let Some(title) = part["text"].as_str().filter(|s| s.starts_with(PREFIX))
                {
                    let mut cost = Cost::default();
                    while let Some(n) = blocks.get(at).and_then(|b| bytes(p, b)) {
                        cost.frames += 1;
                        cost.size += n;
                        at += 1;
                    }
                    if cost.frames > 0 {
                        if !self.removed.contains(known(title)) {
                            total.add(&cost)
                        }
                        groups.push(Group {
                            turn,
                            first,
                            cost,
                            title: title.into(),
                        });
                    }
                } else if let Some(n) = bytes(p, part) {
                    if room.frames == 0 || n > room.size {
                        return Ok(false);
                    }
                    room.frames -= 1;
                    room.size -= n;
                }
            }
        }
        let over = !total.fits(&room, 1);
        let mut used = Cost::default();
        for group in groups.into_iter().rev() {
            if !self.removed.contains(known(&group.title)) {
                if !over {
                    continue;
                }
                used.add(&group.cost);
                if used.fits(
                    &room,
                    if self.fresh.contains(known(&group.title)) {
                        1
                    } else {
                        2
                    },
                ) {
                    continue;
                }
                self.removed.insert(known(&group.title).to_owned());
            }
            let blocks = turns[group.turn][parts(p)]
                .as_array_mut()
                .ok_or("missing observation")?;
            blocks[group.first]["text"] = Value::String(group.title + NOTE);
            blocks.drain(group.first + 1..=group.first + group.cost.frames);
        }
        Ok(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn payload(p: Protocol) -> Value {
        let mut body = json!({});
        body[key(p)] = json!([]);
        body
    }
    fn image(p: Protocol) -> Value {
        let mut b = payload(p);
        crate::media::append_native_image(p, &mut b, "image/png", "AAAA").unwrap();
        b[key(p)][0][parts(p)][0].take()
    }
    fn append_group(p: Protocol, b: &mut Value, id: &str, n: usize) -> String {
        let title = header(id, id, &["path=a；b.png".into()]);
        append(p, b, &title, vec![image(p); n]).unwrap();
        identity(id, id)
    }
    fn count(p: Protocol, b: &Value) -> usize {
        b[key(p)]
            .as_array()
            .unwrap()
            .iter()
            .flat_map(|m| m[parts(p)].as_array().unwrap())
            .filter(|block| bytes(p, block).is_some())
            .count()
    }
    #[test]
    fn both_budgets_group_by_observation_and_remain_cut_across_replay() {
        for p in [
            Protocol::Chat,
            Protocol::AnthropicMessages,
            Protocol::Gemini,
            Protocol::OpenaiResponses,
            Protocol::DeepseekResponses,
            Protocol::DeepseekResponsesLegacy,
        ] {
            let mut b = payload(p);
            crate::media::append_native_image(p, &mut b, "image/png", "BBBB").unwrap();
            let oldest = append_group(p, &mut b, "one", 2);
            let middle = append_group(p, &mut b, "two", 2);
            let last = append_group(p, &mut b, "three", 1);
            let size = "data:image/png;base64,AAAA".len();
            let mut window = Window::default();
            let initial = b.clone();
            assert!(window.fit(p, &mut b, 6, size * 6).unwrap());
            assert_eq!(b, initial);
            window.fresh.insert(middle.clone());
            window.fresh.insert(last.clone());
            assert!(window.fit(p, &mut b, 6, size * 6 - 1).unwrap());
            assert_eq!(count(p, &b), 4);
            assert!(b.to_string().contains("BBBB"));
            assert!(b.to_string().contains(&oldest));
            let mut next = Window::default();
            next.remember(p, &b);
            assert_eq!(next.removed, HashSet::from([oldest]));
            let mut rebuilt = initial.clone();
            assert!(next.fit(p, &mut rebuilt, 10, size * 10).unwrap());
            assert_eq!(rebuilt, b);
            let mut old = Window::default();
            old.fresh.insert(last);
            let mut b = initial;
            assert!(old.fit(p, &mut b, 5, size * 6).unwrap());
            assert_eq!(count(p, &b), 2);
            assert!(old.removed.contains(&middle));
            assert!(!old.fit(p, &mut b, 5, size - 1).unwrap());
        }
    }
    #[test]
    fn a_paid_round_is_found_with_or_without_its_pictures() {
        use super::super::protocol_objects::parts as held;
        for p in [
            Protocol::Chat,
            Protocol::AnthropicMessages,
            Protocol::Gemini,
            Protocol::OpenaiResponses,
        ] {
            let mut shown = payload(p);
            append_group(p, &mut shown, "one", 2);
            append_group(p, &mut shown, "two", 1);
            let paid = held(p, &shown).unwrap();
            let mut without = shown.clone();
            let reasons = HashMap::from([("one".to_owned(), "version_conflict".to_owned())]);
            withhold(p, &mut without, &reasons);
            let without = held(p, &without).unwrap();
            assert_ne!(paid, without);
            for (body, round) in [(&paid, &paid), (&without, &paid), (&paid, &without)] {
                assert_eq!(holding(p, body, round), Some(body.len()));
            }
            let mut another = payload(p);
            append_group(p, &mut another, "three", 2);
            assert_eq!(holding(p, &paid, &held(p, &another).unwrap()), None);
        }
    }
    #[test]
    fn a_changed_source_takes_its_own_pictures_out_and_says_so_once() {
        for p in [
            Protocol::Chat,
            Protocol::AnthropicMessages,
            Protocol::Gemini,
            Protocol::OpenaiResponses,
        ] {
            let mut b = payload(p);
            crate::media::append_native_image(p, &mut b, "image/png", "BBBB").unwrap();
            append_group(p, &mut b, "one", 2);
            append_group(p, &mut b, "two", 1);
            assert_eq!(carried(p, &b), ["one", "two"]);
            let reasons = HashMap::from([("one".to_owned(), "version_conflict".to_owned())]);
            withhold(p, &mut b, &reasons);
            let once = b.clone();
            withhold(p, &mut b, &reasons);
            assert_eq!(b, once);
            assert_eq!((count(p, &b), carried(p, &b)), (2, vec!["two".to_owned()]));
            let said = b.to_string();
            assert_eq!(
                said.matches("（version_conflict），原图像不再随请求发送")
                    .count(),
                1
            );
            assert!(said.contains("BBBB"));
        }
    }
    #[test]
    fn messages_caps_frames_and_preserves_every_receipt() {
        let p = Protocol::AnthropicMessages;
        let mut b = json!({"messages":[{"role":"user","content":[{"type":"tool_result","tool_use_id":"paired","content":"receipt"}]}]});
        let original = b["messages"][0]["content"][0].clone();
        append_group(p, &mut b, "paired", 1);
        let mut w = Window::default();
        w.fresh.insert(append_group(p, &mut b, "new", 20));
        assert!(w.fit(p, &mut b, 32, usize::MAX).unwrap());
        assert_eq!(count(p, &b), 20);
        assert_eq!(b["messages"][0]["content"][0], original);
    }
}
