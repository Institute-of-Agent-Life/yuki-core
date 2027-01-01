use crate::Result;
use regex::Regex;
use serde::{Deserialize, Serialize};
use std::sync::LazyLock;

#[derive(Clone, Copy, Serialize, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct Limits {
    pub max_qq_message_chars: usize,
    pub hard_max_messages: usize,
}
impl Default for Limits {
    fn default() -> Self {
        Self {
            max_qq_message_chars: 1800,
            hard_max_messages: 10,
        }
    }
}

static STRUCTURED: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?m)^[ \t]*(?:`{3}|~~~|[-*+]\s+|\d+[.)、]\s+|>\s+|#{1,6}\s+|\|.*\|[ \t]*$)")
        .unwrap()
});
static FENCED: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?s)(`{3}[^\n]*\n.*?\n`{3}|~~~[^\n]*\n.*?\n~~~)").unwrap());
static WHOLE_FENCE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?s)\A(?:`{3}[^\n]*\n.*?\n`{3}|~~~[^\n]*\n.*?\n~~~)\z").unwrap());
static PARAGRAPH: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\n\s*\n").unwrap());

fn sections(text: &str, max: usize) -> Vec<String> {
    if text.is_empty() {
        return Vec::new();
    }
    if STRUCTURED.is_match(text) {
        return vec![text.into()];
    }
    let lines: Vec<_> = text
        .split('\n')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect();
    match lines.len() {
        0 | 1 => vec![text.into()],
        n if n <= max => lines.into_iter().map(str::to_owned).collect(),
        n => {
            let mut groups = vec![Vec::new(); max];
            for (i, line) in lines.into_iter().enumerate() {
                groups[i * max / n].push(line);
            }
            groups.into_iter().map(|g| g.join("\n")).collect()
        }
    }
}
fn hard(s: &str, limit: usize) -> Vec<String> {
    let chars: Vec<char> = s.chars().collect();
    chars.chunks(limit).map(|p| p.iter().collect()).collect()
}
fn sentences(text: &str, limit: usize) -> Vec<String> {
    let mut out = Vec::new();
    let mut current = String::new();
    for s in text.split_inclusive(['。', '！', '？', '!', '?', '；', ';']) {
        let n = s.chars().count();
        if n > limit {
            if !current.is_empty() {
                out.push(std::mem::take(&mut current));
            }
            out.extend(hard(s, limit));
        } else {
            if current.chars().count() + n > limit {
                out.push(std::mem::take(&mut current));
            }
            current.push_str(s);
        }
    }
    if !current.is_empty() {
        out.push(current);
    }
    out
}
fn pieces<'a>(s: &'a str, re: &Regex) -> Vec<&'a str> {
    let mut parts = Vec::new();
    let mut start = 0;
    for m in re.find_iter(s) {
        if start < m.start() {
            parts.push(&s[start..m.start()]);
        }
        parts.push(m.as_str());
        start = m.end();
    }
    if start < s.len() {
        parts.push(&s[start..]);
    }
    parts
}
fn paragraphs(text: &str, limit: usize) -> Vec<String> {
    let mut chunks = Vec::new();
    let mut current = String::new();
    for p in pieces(text, &PARAGRAPH) {
        let n = p.chars().count();
        if n > limit {
            chunks.push(std::mem::take(&mut current));
            chunks.extend(sentences(p, limit));
        } else {
            if current.chars().count() + n > limit {
                chunks.push(std::mem::take(&mut current));
            }
            current.push_str(p);
        }
    }
    chunks.push(current);
    chunks
        .into_iter()
        .map(|s| s.trim().into())
        .filter(|s: &String| !s.is_empty())
        .collect()
}
fn fenced(block: &str, limit: usize) -> Vec<String> {
    let lines: Vec<_> = block.lines().collect();
    if block.chars().count() <= limit || lines.len() < 3 {
        return vec![block.into()];
    }
    let (opening, closing) = (lines[0], lines[lines.len() - 1]);
    let available = limit
        .saturating_sub(opening.chars().count() + closing.chars().count() + 2)
        .max(1);
    let wrap = |body: String| format!("{opening}\n{body}\n{closing}");
    let mut out = Vec::new();
    let mut body = Vec::new();
    let mut length = 0;
    for line in &lines[1..lines.len() - 1] {
        let n = line.chars().count();
        let extra = n + usize::from(!body.is_empty());
        if !body.is_empty() && length + extra > available {
            out.push(wrap(body.join("\n")));
            body.clear();
            length = 0;
        }
        if n > available {
            out.extend(hard(line, available).into_iter().map(wrap));
            continue;
        }
        body.push(*line);
        length += extra;
    }
    if !body.is_empty() {
        out.push(wrap(body.join("\n")));
    }
    out
}
/// `hard_max_messages` is how many messages the lines of a chat are grouped into. A part cut at the length of a message
/// is never joined back: a longer text takes more messages, as upstream's `services/message_splitter.py` has it.
pub fn plain(text: &str, limits: Limits) -> Vec<String> {
    let limit = limits.max_qq_message_chars;
    let mut chunks = Vec::new();
    for s in sections(text, limits.hard_max_messages) {
        if s.chars().count() <= limit {
            chunks.push(s);
            continue;
        }
        for part in pieces(&s, &FENCED) {
            if part.starts_with("```") || part.starts_with("~~~") {
                chunks.extend(fenced(part, limit));
            } else {
                chunks.extend(paragraphs(part, limit));
            }
        }
    }
    chunks
}

/// A message whose mentions are known by where they stand, in characters: each its start, its end and which one it is.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Spanned {
    pub text: Vec<char>,
    pub mentions: Vec<(usize, usize, usize)>,
}

impl Spanned {
    fn slice(&self, start: usize, end: usize) -> Self {
        Self {
            text: self.text[start..end].to_vec(),
            mentions: self
                .mentions
                .iter()
                .filter(|(from, to, _)| start <= *from && *to <= end)
                .map(|(from, to, which)| (from - start, to - start, *which))
                .collect(),
        }
    }

    fn push(&mut self, other: &Self) {
        let at = self.text.len();
        self.text.extend(&other.text);
        self.mentions.extend(
            other
                .mentions
                .iter()
                .map(|(from, to, which)| (from + at, to + at, *which)),
        );
    }
}

/// Where `re` is found, in characters.
fn found(re: &Regex, text: &[char]) -> Vec<(usize, usize)> {
    let words: String = text.iter().collect();
    let (mut bytes, mut chars) = (0, 0);
    let mut place = |at: usize| {
        chars += words[bytes..at].chars().count();
        bytes = at;
        chars
    };
    re.find_iter(&words)
        .map(|m| (place(m.start()), place(m.end())))
        .collect()
}

fn trimmed(text: &[char], start: usize, end: usize) -> (usize, usize) {
    let blank = |c: &&char| c.is_whitespace();
    let part = &text[start..end];
    let front = part.iter().take_while(blank).count();
    let back = part[front..].iter().rev().take_while(blank).count();
    (start + front, end - back)
}

/// These parts of a message. One that would cut a mention goes on to the end of the next.
fn parts(message: &Spanned, ranges: &[(usize, usize)]) -> Vec<Spanned> {
    let cuts = |start: usize, end: usize| {
        let cut = |(from, to, _): &(usize, usize, usize)| *from < end && end < *to;
        let begun = |(from, to, _): &(usize, usize, usize)| *from < start && start < *to;
        message.mentions.iter().any(|m| cut(m) || begun(m))
    };
    let mut out = Vec::new();
    let mut pending: Option<usize> = None;
    for (start, end) in ranges {
        let start = pending.take().unwrap_or(*start);
        if cuts(start, *end) {
            pending = Some(start);
        } else {
            out.push(message.slice(start, *end));
        }
    }
    if let Some(start) = pending {
        out.push(message.slice(start, message.text.len()));
    }
    out
}

/// Upstream's `split_transport_message`: cuts by length alone, before a mention that would not fit.
fn slices(message: &Spanned, limit: usize) -> Result<Vec<Spanned>> {
    if message.text.len() <= limit {
        return Ok(vec![message.clone()]);
    }
    let mut out = Vec::new();
    let mut start = 0;
    while start < message.text.len() {
        let mut end = (start + limit).min(message.text.len());
        if let Some((from, _, _)) = message
            .mentions
            .iter()
            .find(|(from, to, _)| *from < end && end < *to)
        {
            end = *from;
        }
        if end == start {
            return Err(crate::tools::contract::Refusal::new(
                "mention_exceeds_platform_limit",
                "提到的名字比一条消息能有的字数还长，未发送",
            )
            .into());
        }
        out.push(message.slice(start, end));
        start = end;
    }
    Ok(out)
}

/// Upstream's `_plain_ranges`: paragraphs, then sentences, then lengths, as places in the text.
fn plain_ranges(text: &[char], limit: usize) -> Vec<(usize, usize)> {
    let mut paragraphs = Vec::new();
    let mut start = 0;
    for (from, to) in found(&PARAGRAPH, text) {
        if start < from {
            paragraphs.push((start, from));
        }
        paragraphs.push((from, to));
        start = to;
    }
    if start < text.len() {
        paragraphs.push((start, text.len()));
    }
    let mut ranges = Vec::new();
    let mut current = (0, 0);
    for (start, end) in paragraphs {
        if end - start > limit {
            ranges.push(current);
            current = (end, end);
            let mut line = (start, start);
            let mut from = start;
            for to in start + 1..=end {
                let ends = matches!(text[to - 1], '。' | '！' | '？' | '!' | '?' | '；' | ';');
                if !ends && to != end {
                    continue;
                }
                if to - from > limit {
                    ranges.push(line);
                    ranges.extend(
                        (from..to)
                            .step_by(limit)
                            .map(|at| (at, (at + limit).min(to))),
                    );
                    line = (to, to);
                } else if to - line.0 <= limit {
                    line.1 = to;
                } else {
                    ranges.push(line);
                    line = (from, to);
                }
                from = to;
            }
            ranges.push(line);
        } else if end - current.0 <= limit {
            current.1 = end;
        } else {
            ranges.push(current);
            current = (start, end);
        }
    }
    ranges.push(current);
    ranges
        .into_iter()
        .map(|(start, end)| trimmed(text, start, end))
        .filter(|(start, end)| start < end)
        .collect()
}

/// A fenced block in pieces, each in the fence. None when a mention stands in the fence itself, which no piece may
/// repeat.
fn spanned_fence(block: &Spanned, limit: usize) -> Result<Option<Vec<Spanned>>> {
    let whole: String = block.text.iter().collect();
    if !WHOLE_FENCE.is_match(&whole) {
        return Ok(None);
    }
    let breaks = |c: &char| *c == '\n';
    let (Some(first), Some(last)) = (
        block.text.iter().position(breaks),
        block.text.iter().rposition(breaks),
    ) else {
        return Ok(None);
    };
    let inside = |(from, to, _): &(usize, usize, usize)| first < *from && *to <= last;
    if first >= last || !block.mentions.iter().all(inside) {
        return Ok(None);
    }
    let (opening, closing) = (
        block.slice(0, first + 1),
        block.slice(last, block.text.len()),
    );
    let body = block.slice(first + 1, last);
    let available = limit
        .saturating_sub(opening.text.len() + closing.text.len())
        .max(1);
    let mut groups: Vec<(usize, usize)> = Vec::new();
    let mut start = 0;
    for line in body.text.split_inclusive(|c| *c == '\n') {
        let end = start + line.len() - usize::from(line.ends_with(&['\n']));
        match groups.last_mut() {
            Some(group) if end - group.0 <= available => group.1 = end,
            _ => groups.push((start, end)),
        }
        start += line.len();
    }
    let mut out = Vec::new();
    for part in parts(&body, &groups) {
        for piece in slices(&part, available)? {
            let mut wrapped = opening.clone();
            wrapped.push(&piece);
            wrapped.push(&closing);
            out.push(wrapped);
        }
    }
    Ok(Some(out))
}

fn structure(message: &Spanned, limit: usize) -> Result<Vec<Spanned>> {
    if message.text.len() <= limit {
        return Ok(vec![message.clone()]);
    }
    let mut ranges = Vec::new();
    let mut start = 0;
    for (from, to) in found(&FENCED, &message.text) {
        if start < from {
            ranges.push((start, from));
        }
        ranges.push((from, to));
        start = to;
    }
    if start < message.text.len() {
        ranges.push((start, message.text.len()));
    }
    let mut out = Vec::new();
    for section in parts(message, &ranges) {
        if let Some(fenced) = spanned_fence(&section, limit)? {
            out.extend(fenced);
            continue;
        }
        for part in parts(&section, &plain_ranges(&section.text, limit)) {
            out.extend(slices(&part, limit)?);
        }
    }
    Ok(out)
}

/// The same of a text with mentions, whose length is that of what they show: upstream's `render_message`. None is cut
/// in two, and none is said twice.
pub fn spanned(message: Spanned, limits: Limits) -> Result<Vec<Spanned>> {
    let (limit, max) = (limits.max_qq_message_chars, limits.hard_max_messages);
    if message.mentions.is_empty() {
        let text: String = message.text.iter().collect();
        return Ok(plain(&text, limits)
            .into_iter()
            .map(|text| Spanned {
                text: text.chars().collect(),
                mentions: Vec::new(),
            })
            .collect());
    }
    let words: String = message.text.iter().collect();
    let mut lines = Vec::new();
    if !STRUCTURED.is_match(&words) {
        let mut start = 0;
        for line in message.text.split_inclusive(|c| *c == '\n') {
            let (from, to) = trimmed(&message.text, start, start + line.len());
            if from < to {
                lines.push((from, to));
            }
            start += line.len();
        }
    }
    if lines.len() < 2 {
        return structure(&message, limit);
    }
    let mut sections = parts(&message, &lines);
    if sections.len() > max {
        let mut groups: Vec<Option<Spanned>> = vec![None; max];
        let count = sections.len();
        for (i, section) in sections.iter().enumerate() {
            match &mut groups[i * max / count] {
                Some(group) => {
                    group.text.push('\n');
                    group.push(section);
                }
                empty => *empty = Some(section.clone()),
            }
        }
        sections = groups.into_iter().flatten().collect();
    }
    let mut out = Vec::new();
    for section in &sections {
        out.extend(structure(section, limit)?);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn replays_v4_oracle_chunks() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../fixtures/social/split-gold.json")).unwrap();
        for c in fixture["cases"].as_array().unwrap() {
            let limits = Limits {
                max_qq_message_chars: c["limit"].as_u64().unwrap() as usize,
                hard_max_messages: c["cap"].as_u64().unwrap() as usize,
            };
            assert_eq!(
                serde_json::json!(plain(c["text"].as_str().unwrap(), limits)),
                c["expected"],
                "{}",
                c["text"]
            );
        }
    }

    /// What upstream's `render_message` makes of the same texts, three messages at most for their lines.
    #[test]
    fn a_mention_is_as_long_as_it_reads_and_is_said_once() {
        let name = Regex::new("@[a-zA-Z]+").unwrap();
        let split = |text: &str, limit: usize| {
            let text: Vec<char> = text.chars().collect();
            let mentions = found(&name, &text)
                .into_iter()
                .enumerate()
                .map(|(which, (from, to))| (from, to, which))
                .collect();
            let limits = Limits {
                max_qq_message_chars: limit,
                hard_max_messages: 3,
            };
            spanned(Spanned { text, mentions }, limits)
        };
        let shown = |part: &Spanned| {
            let read = |from: usize, to: usize| part.text[from..to].iter().collect::<String>();
            let named: Vec<String> = part.mentions.iter().map(|m| read(m.0, m.1)).collect();
            json!([read(0, part.text.len()), named])
        };
        for (text, limit, expected) in [
            (
                "@Alice 0123456789",
                6,
                json!([["@Alice", ["@Alice"]], ["01234", []], ["56789", []]]),
            ),
            (
                "~~~ @all\n甲甲甲甲甲甲甲甲甲甲甲甲\n乙乙乙乙乙乙乙乙乙乙乙乙\n~~~",
                24,
                json!([
                    ["~~~ @all\n甲甲甲甲甲甲甲甲甲甲甲甲\n乙乙", ["@all"]],
                    ["乙乙乙乙乙乙乙乙乙乙\n~~~", []]
                ]),
            ),
            (
                "~~~ x\n甲甲 @Alice 乙\n丙丙丙丙丙丙\n~~~",
                20,
                json!([
                    ["~~~ x\n甲甲 @Alice \n~~~", ["@Alice"]],
                    ["~~~ x\n乙\n~~~", []],
                    ["~~~ x\n丙丙丙丙丙丙\n~~~", []]
                ]),
            ),
            (
                "一二三四@Alice五六七八九十。@Bob好",
                8,
                json!([
                    ["一二三四", []],
                    ["@Alice五六", ["@Alice"]],
                    ["七八九十", []],
                    ["。", []],
                    ["@Bob好", ["@Bob"]]
                ]),
            ),
            (
                "第一句。@Alice在吗？再说一句\n\n另一段 @Bob",
                10,
                json!([
                    ["第一句。", []],
                    ["@Alice在吗？", ["@Alice"]],
                    ["再说一句", []],
                    ["另一段 @Bob", ["@Bob"]]
                ]),
            ),
            (
                "甲@Alice\n乙\n丙@Bob\n丁",
                50,
                json!([
                    ["甲@Alice\n乙", ["@Alice"]],
                    ["丙@Bob", ["@Bob"]],
                    ["丁", []]
                ]),
            ),
            (
                "- 前文 @Bob\n```\n一二三四五六七八九十\n```\n@Alice 后文",
                16,
                json!([
                    ["- 前文 @Bob", ["@Bob"]],
                    ["```\n一二三四五六七八\n```", []],
                    ["```\n九十\n```", []],
                    ["@Alice 后文", ["@Alice"]]
                ]),
            ),
        ] {
            let parts = split(text, limit).unwrap();
            let got: Vec<_> = parts.iter().map(shown).collect();
            assert_eq!(json!(got), expected, "{text}");
        }
        assert!(split("@Alice", 5).is_err());
    }
}
