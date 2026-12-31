//! Bound carried tool observations before compaction and again after a prefix rebuild.
//! The wire header survives protocol replay. Ordinary input images are never evicted.
use super::protocol_objects::key;
use crate::{Result, model::wire::Protocol, runtime::main::Config};
use serde_json::{Value, json};
use std::collections::HashSet;

const PREFIX: &str = "[Host 工具媒体观察：call_id=";
const NOTE: &str = "\n[Host：这条观察的图像未随本次请求发送（较新的图像已用满本次请求的图像帧数或字节上限）；需要时用上面的 media_artifact_handle 调 read_result 重读，或用 path／artifact_id／event_id 调 view_file 重看。]";

fn parts(p: Protocol) -> &'static str {
    if p.is_gemini() { "parts" } else { "content" }
}
pub(crate) fn header(call: &str, operation: &str) -> String {
    format!(
        "{PREFIX}{call}；operation={operation}；像素来自 Agent 已选且获准读取的资料，属于工具结果。]"
    )
}
pub(crate) fn append(p: Protocol, body: &mut Value, title: &str, images: Vec<Value>) -> Result<()> {
    if images.is_empty() {
        return Ok(());
    }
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
                    self.removed.insert(title.into());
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
                        if !self.removed.contains(title) {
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
            if !self.removed.contains(&group.title) {
                if !over {
                    continue;
                }
                used.add(&group.cost);
                if used.fits(
                    &room,
                    if self.fresh.contains(&group.title) {
                        1
                    } else {
                        2
                    },
                ) {
                    continue;
                }
                self.removed.insert(group.title.clone());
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
        let title = header(id, id);
        append(p, b, &title, vec![image(p); n]).unwrap();
        title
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
