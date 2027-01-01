//! The words themselves: where a name stands in a message, a sent message or stored JSON, and what is left once
//! it is taken out. Nothing here knows whose a number was.
use crate::ingress::admit::{Frame, Segment};
use serde_json::{Value, json};
use std::collections::BTreeSet;

pub(super) const MARKER: &str = "[已删除用户]";
pub(super) type Names = BTreeSet<String>;

fn word(c: char) -> bool {
    c.is_ascii_alphanumeric() || matches!(c, '_' | '-')
}

/// Byte ranges where a whole name stands, the longest name first. A name inside a longer number or
/// word is not one, and neither is any part of a marker already there: an account may be called what it says.
pub(super) fn find(text: &str, names: &BTreeSet<String>) -> Vec<(usize, usize)> {
    let mut found = Vec::new();
    let mut before = None;
    let mut at = 0;
    while let Some(next) = text[at..].chars().next() {
        if text[at..].starts_with(MARKER) {
            before = MARKER.chars().next_back();
            at += MARKER.len();
            continue;
        }
        let hit = names
            .iter()
            .filter(|name| !name.is_empty() && !before.is_some_and(word))
            .filter(|name| {
                text[at..]
                    .strip_prefix(name.as_str())
                    .is_some_and(|rest| !rest.chars().next().is_some_and(word))
            })
            .map(String::len)
            .max();
        let end = at + hit.unwrap_or(next.len_utf8());
        if hit.is_some() {
            found.push((at, end));
        }
        before = text[..end].chars().next_back();
        at = end;
    }
    found
}

/// One change to a text. A number split over several segments leaves its marker in the first of them.
#[derive(Clone, Copy)]
struct Edit {
    start: usize,
    end: usize,
    mark: bool,
}
impl Edit {
    fn whole(&(start, end): &(usize, usize)) -> Self {
        Self {
            start,
            end,
            mark: true,
        }
    }
}

fn replaced(text: &str, edits: &[Edit]) -> String {
    let mut output = String::with_capacity(text.len());
    let mut last = 0;
    for edit in edits {
        output.push_str(&text[last..edit.start]);
        if edit.mark {
            output.push_str(MARKER);
        }
        last = edit.end;
    }
    output.push_str(&text[last..]);
    output
}

pub(super) fn clean(text: &str, names: &BTreeSet<String>) -> String {
    let edits: Vec<_> = find(text, names).iter().map(Edit::whole).collect();
    replaced(text, &edits)
}

/// The parts of joined ranges that fall in each part of the joined text.
fn split(parts: &[usize], ranges: &[(usize, usize)]) -> Vec<Vec<Edit>> {
    let mut base = 0;
    parts
        .iter()
        .map(|&length| {
            let from = base;
            base += length;
            ranges
                .iter()
                .filter_map(|&(start, end)| {
                    let (low, high) = (start.max(from), end.min(from + length));
                    (low < high).then(|| Edit {
                        start: low - from,
                        end: high - from,
                        mark: start >= from,
                    })
                })
                .collect()
        })
        .collect()
}

/// Clean adjoining texts as the one text a reader sees.
fn clean_run(texts: &mut [&mut String], names: &BTreeSet<String>) {
    let joined: String = texts.iter().map(|text| text.as_str()).collect();
    let lengths: Vec<_> = texts.iter().map(|text| text.len()).collect();
    for (text, edits) in texts.iter_mut().zip(split(&lengths, &find(&joined, names))) {
        **text = replaced(text, &edits);
    }
}

/// Where each text segment stands in the message's own text, or nothing when the two do not agree.
fn placed(text: &str, segments: &[Segment]) -> Option<Vec<usize>> {
    let mut at = 0;
    let mut starts = Vec::new();
    for segment in segments {
        match segment {
            Segment::Text { text: part } => {
                let start = if text[at..].starts_with(part.as_str()) {
                    at
                } else {
                    at + text[at..].find(part.as_str())?
                };
                starts.push(start);
                at = start + part.len();
            }
            Segment::Mention {
                span: Some(span), ..
            } => {
                let end = text
                    .char_indices()
                    .nth(span.end)
                    .map_or(text.len(), |(byte, _)| byte);
                at = at.max(end);
            }
            _ => {}
        }
    }
    Some(starts)
}

/// The names in a message as its readers see it: in its own text, and in its text segments joined, which is
/// what memory reads. Returns the edits of the own text and the ranges of the joined segments.
fn locate(frame: &Frame, names: &BTreeSet<String>) -> (Vec<Edit>, Vec<(usize, usize)>) {
    let parts: Vec<&str> = frame
        .segments
        .iter()
        .filter_map(|segment| match segment {
            Segment::Text { text } => Some(text.as_str()),
            _ => None,
        })
        .collect();
    let joined = find(&parts.concat(), names);
    let Some(text) = &frame.text else {
        return (Vec::new(), joined);
    };
    let mut own: Vec<Edit> = find(text, names).iter().map(Edit::whole).collect();
    let Some(starts) = placed(text, &frame.segments) else {
        return (own, joined);
    };
    let mut from = 0;
    let slots: Vec<(usize, usize, usize)> = parts
        .iter()
        .zip(starts)
        .map(|(part, start)| {
            let slot = (from, start, part.len());
            from += part.len();
            slot
        })
        .collect();
    let mut ranges = Vec::new();
    for edit in &own {
        let mut covered: Option<(usize, usize)> = None;
        for &(base, start, length) in &slots {
            let (low, high) = (edit.start.max(start), edit.end.min(start + length));
            if low < high {
                let (low, high) = (base + low - start, base + high - start);
                covered = Some((covered.map_or(low, |(first, _)| first), high));
            }
        }
        ranges.extend(covered);
    }
    for (first, last) in joined {
        if ranges.iter().any(|&(a, b)| a < last && first < b) {
            continue;
        }
        ranges.push((first, last));
        for &(base, start, length) in &slots {
            let (low, high) = (first.max(base), last.min(base + length));
            if low < high {
                own.push(Edit {
                    start: start + low - base,
                    end: start + high - base,
                    mark: first >= base,
                });
            }
        }
    }
    own.sort_by_key(|edit| edit.start);
    ranges.sort_unstable();
    (own, ranges)
}

/// Mention spans count Unicode scalars, not bytes: where each edit is, and how long what replaces it is.
fn scalars(text: &str, edits: &[Edit]) -> Vec<(usize, usize, usize)> {
    let width = MARKER.chars().count();
    edits
        .iter()
        .map(|edit| {
            let first = text[..edit.start].chars().count();
            (
                first,
                first + text[edit.start..edit.end].chars().count(),
                if edit.mark { width } else { 0 },
            )
        })
        .collect()
}

/// Where a scalar offset lands after the edits. An offset inside a replaced name moves to the
/// marker's near edge.
fn moved(at: usize, edits: &[(usize, usize, usize)], end: bool) -> usize {
    let mut output = 0_usize;
    let mut last = 0;
    for &(start, stop, width) in edits {
        if start >= at {
            break;
        }
        output += start - last;
        if stop > at {
            return if end { output + width } else { output };
        }
        output += width;
        last = stop;
    }
    output.saturating_add(at - last)
}

/// Take the forgotten person out of one frame. `hits` numbers its mention segments in order; `names`
/// gains the numbers those mentions carried.
pub(super) fn redact(frame: &mut Frame, hits: &BTreeSet<usize>, names: &mut BTreeSet<String>) {
    let carried = frame
        .segments
        .iter()
        .filter_map(|segment| match segment {
            Segment::Mention { native, .. } => Some(native),
            _ => None,
        })
        .enumerate()
        .filter(|(n, _)| hits.contains(n))
        .filter_map(|(_, native)| native.clone())
        .filter(|native| native != "all" && native != MARKER);
    names.extend(carried);
    let (own, ranges) = locate(frame, names);
    let edits = if let Some(text) = &mut frame.text {
        let edits = scalars(text, &own);
        *text = replaced(text, &own);
        edits
    } else {
        // Without its own text the message reads as its text segments joined, and spans count in that.
        let joined: String = frame
            .segments
            .iter()
            .filter_map(|segment| match segment {
                Segment::Text { text } => Some(text.as_str()),
                _ => None,
            })
            .collect();
        let whole: Vec<_> = ranges.iter().map(Edit::whole).collect();
        scalars(&joined, &whole)
    };
    let mut texts: Vec<&mut String> = frame
        .segments
        .iter_mut()
        .filter_map(|segment| match segment {
            Segment::Text { text } => Some(text),
            _ => None,
        })
        .collect();
    let lengths: Vec<_> = texts.iter().map(|text| text.len()).collect();
    for (text, edits) in texts.iter_mut().zip(split(&lengths, &ranges)) {
        **text = replaced(text, &edits);
    }
    let mut mention = 0;
    for segment in &mut frame.segments {
        match segment {
            Segment::Mention {
                account,
                native,
                label,
                span,
            } => {
                if hits.contains(&mention) {
                    *account = None;
                    *native = Some(MARKER.into());
                    *label = MARKER.into();
                } else {
                    *label = clean(label, names);
                }
                if let Some(span) = span {
                    span.start = moved(span.start, &edits, false);
                    span.end = moved(span.end, &edits, true);
                }
                mention += 1;
            }
            Segment::Media {
                reference,
                sticker,
                name,
                ..
            } => {
                *reference = clean(reference, names);
                if let Some(name) = name {
                    *name = clean(name, names);
                }
                if let Some(sticker) = sticker {
                    sticker.summary = clean(&sticker.summary, names);
                }
            }
            Segment::Reply {
                snapshot: Some(snapshot),
                ..
            } => {
                snapshot.text = clean(&snapshot.text, names);
                clean_run(&mut snapshot.segments.iter_mut().collect::<Vec<_>>(), names);
                for item in &mut snapshot.attachments {
                    *item = clean(item, names);
                }
                for item in &mut snapshot.media {
                    item.reference = clean(&item.reference, names);
                }
            }
            _ => {}
        }
    }
}

/// The mentions column repeats each mention segment in order. The forgotten Person ID goes too: every reader
/// of the column may show it to a model. The `mention_cleanups` row is what keeps plugins from reading this
/// event again (`participation_erased_mentions`).
pub(super) fn annotate(rows: &mut [Value], frame: &Frame, hits: &BTreeSet<usize>) {
    let segments = frame.segments.iter().filter_map(|segment| match segment {
        Segment::Mention { label, span, .. } => Some((label, span)),
        _ => None,
    });
    for (n, (row, (label, span))) in rows.iter_mut().zip(segments).enumerate() {
        if hits.contains(&n) {
            row["native"] = json!(MARKER);
            row["account"] = Value::Null;
            row["assignment"] = Value::Null;
            row["original"] = Value::Null;
        }
        row["label"] = json!(label);
        if let Some(span) = span {
            row["text_start"] = json!(span.start);
            row["text_end"] = json!(span.end);
        }
    }
}

/// A field that says whose or which account something is. Only there is a JSON number a person's.
fn identity(key: &str) -> bool {
    matches!(
        key,
        "qq" | "uin"
            | "native"
            | "account"
            | "user"
            | "owner"
            | "sender"
            | "target"
            | "actor"
            | "operator"
            | "peer"
            | "member"
            | "contact"
    ) || [
        "native_id",
        "account_id",
        "user_id",
        "owner_id",
        "sender_id",
        "target_id",
        "actor_id",
        "operator_id",
        "peer_id",
        "member_id",
        "contact_id",
    ]
    .iter()
    .any(|name| key.ends_with(name))
}

/// A field that counts or versions something, whatever type it is written in. The whole last word counts, so
/// `account` is none.
fn counter(key: &str) -> bool {
    [
        "revision",
        "version",
        "generation",
        "epoch",
        "sequence",
        "watermark",
        "count",
        "size",
    ]
    .iter()
    .any(|name| {
        key.strip_suffix(name)
            .is_some_and(|rest| rest.is_empty() || rest.ends_with('_'))
    })
}

/// Where the object at hand says its accounts are, as far as it does.
#[derive(Clone, Copy, Default)]
pub(super) struct Place<'a> {
    pub(super) platform: Option<&'a str>,
    pub(super) namespace: Option<&'a str>,
}

/// Parsed JSON, so that a number written as a number goes too and the rest stays valid. An object that names
/// its platform or account space is cleaned by the numbers held there.
pub(super) fn redact_field(
    key: &str,
    value: &mut Value,
    place: Place<'_>,
    held: &dyn Fn(Place<'_>) -> Names,
) {
    let person = |text: &str| held(place).contains(text);
    match value {
        Value::String(text) if !counter(key) => *text = clean(text, &held(place)),
        Value::Number(number) if (identity(key) || person(key)) && person(&number.to_string()) => {
            *value = json!(MARKER);
        }
        Value::Array(items) => {
            for item in items {
                redact_field(key, item, place, held);
            }
        }
        Value::Object(fields) => {
            let own = |key: &str| fields.get(key).and_then(Value::as_str).map(str::to_owned);
            let (platform, namespace) = (own("platform"), own("namespace"));
            // A space belongs to its platform, so another platform does not inherit it.
            let elsewhere = place
                .platform
                .is_some_and(|outer| platform.as_deref().is_some_and(|own| own != outer));
            let place = Place {
                platform: platform.as_deref().or(place.platform),
                namespace: namespace
                    .as_deref()
                    .or(place.namespace.filter(|_| !elsewhere)),
            };
            let names = held(place);
            *fields = std::mem::take(fields)
                .into_iter()
                .map(|(key, mut item)| {
                    redact_field(&key, &mut item, place, held);
                    (clean(&key, &names), item)
                })
                .collect();
        }
        _ => {}
    }
}

pub(super) fn redact_json(value: &mut Value, names: &Names) {
    redact_field("", value, Place::default(), &|_| names.clone());
}

/// Whether this OneBot message mentions one of the names, or is `known` to by its event; if so, they are out of
/// its segments. The address it was sent to is not part of the message.
pub(super) fn redact_sent(body: &mut Value, names: &BTreeSet<String>, known: bool) -> bool {
    if !body["message"].is_array() {
        // An uploaded file is one message of its own, and its name is all it says.
        if known && let Some(Value::String(name)) = body.get_mut("name") {
            *name = clean(name, names);
        }
        return known;
    }
    let Some(parts) = body["message"].as_array_mut() else {
        return false;
    };
    let named = |part: &Value| {
        let target = &part["data"]["qq"];
        part["type"] == "at"
            && target
                .as_str()
                .map(str::to_owned)
                .or_else(|| target.as_u64().map(|n| n.to_string()))
                .is_some_and(|n| n != MARKER && names.contains(&n))
    };
    if !known && !parts.iter().any(named) {
        return false;
    }
    let mut run: Vec<&mut String> = Vec::new();
    for part in parts {
        if named(part) {
            clean_run(&mut run, names);
            run.clear();
            part["data"] = json!({"qq":MARKER});
            if let Some(part) = part.as_object_mut() {
                part.remove("mention");
            }
            continue;
        }
        let kind = part["type"].as_str().unwrap_or_default().to_owned();
        let Some(data) = part.get_mut("data") else {
            continue;
        };
        // Texts next to each other read as one, so a number may stand across two of them.
        if kind == "text" && data["text"].is_string() {
            if let Some(Value::String(text)) = data.get_mut("text") {
                run.push(text);
            }
            continue;
        }
        clean_run(&mut run, names);
        run.clear();
        if !matches!(kind.as_str(), "at" | "reply" | "face") {
            redact_json(data, names);
        }
    }
    clean_run(&mut run, names);
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    fn names(items: &[&str]) -> BTreeSet<String> {
        items.iter().map(|s| (*s).to_owned()).collect()
    }

    fn frame(text: Option<&str>, segments: Value) -> Frame {
        serde_json::from_value(json!({
            "source":"s","native_id":null,"account":"a","bot_stage":"b","space":null,"topic":null,
            "occurred":1,"observed":1,"kind":"message","segments":segments,"text":text,
        }))
        .unwrap()
    }

    #[test]
    fn only_a_whole_number_is_the_person() {
        let n = names(&["1001", "10015"]);
        assert_eq!(
            clean("1001 问 10012、21001、1001-2、a1001，(1001)：10015", &n),
            "[已删除用户] 问 10012、21001、1001-2、a1001，([已删除用户])：[已删除用户]"
        );
        assert_eq!(clean("", &n), "");
        assert_eq!(clean("1001", &names(&[""])), "1001");
    }

    #[test]
    fn a_marker_is_never_matched_again() {
        let n = names(&["已删除用户", MARKER, "1001"]);
        let once = clean("问 已删除用户 和1001", &n);
        assert_eq!(once, format!("问 {MARKER} 和{MARKER}"));
        assert_eq!(clean(&once, &n), once);
        let mut sent = json!({"message":[{"type":"at","data":{"qq":MARKER}},{"type":"text","data":{"text":once}}]});
        assert!(!redact_sent(&mut sent, &n, false));
    }

    #[test]
    fn a_message_known_by_its_event_loses_the_number_without_a_mention() {
        let mut sent = json!({"message":[{"type":"text","data":{"text":"好的 1001"}}]});
        assert!(redact_sent(&mut sent, &names(&["1001"]), true));
        assert_eq!(
            sent,
            json!({"message":[{"type":"text","data":{"text":format!("好的 {MARKER}")}}]})
        );
    }

    #[test]
    fn spans_follow_the_text_they_name() {
        let text = "😸1001 [提及1001] 和 [提及Agent] 1001";
        let span = |part: &str| {
            let start = text[..text.find(part).unwrap()].chars().count();
            (start, start + part.chars().count())
        };
        let (person, agent) = (span("[提及1001]"), span("[提及Agent]"));
        let mut f = frame(
            Some(text),
            json!([
                {"type":"mention","account":"x","native":"1001","label":"Bob","span":{"segment":0,"start":person.0,"end":person.1}},
                {"type":"mention","account":"y","native":"9","label":"9","span":{"segment":1,"start":agent.0,"end":agent.1}},
                {"type":"reply","native_id":"1001","snapshot":{"text":"1001 说","segments":["1001"],"attachments":[]}},
            ]),
        );
        let mut rows = vec![
            json!({"position":0,"native":"1001","label":"Bob","account":"x","assignment":"s","original":"p","text_start":0,"text_end":0}),
            json!({"position":1,"native":"9","label":"9","account":"y","assignment":"t","original":null,"text_start":0,"text_end":0}),
        ];
        let hits = BTreeSet::from([0]);
        let mut known = BTreeSet::new();
        redact(&mut f, &hits, &mut known);
        annotate(&mut rows, &f, &hits);
        let output: Vec<char> = f.text.as_ref().unwrap().chars().collect();
        let part = |row: &Value| {
            let at = |key: &str| usize::try_from(row[key].as_u64().unwrap()).unwrap();
            output[at("text_start")..at("text_end")]
                .iter()
                .collect::<String>()
        };
        assert_eq!(part(&rows[0]), "[提及[已删除用户]]");
        assert_eq!(part(&rows[1]), "[提及Agent]");
        assert_eq!(rows[0]["original"], Value::Null);
        assert_eq!(rows[0]["account"], Value::Null);
        assert_eq!(rows[1]["account"], "y");
        let saved = serde_json::to_value(&f).unwrap();
        assert_eq!(saved["segments"][0]["native"], MARKER);
        assert_eq!(saved["segments"][0]["label"], MARKER);
        assert_eq!(saved["segments"][2]["native_id"], "1001");
        assert_eq!(
            saved["segments"][2]["snapshot"]["text"],
            format!("{MARKER} 说")
        );
        // A second pass over what is stored changes nothing.
        let mut again = f.clone();
        redact(&mut again, &hits, &mut known);
        assert!(again == f);
    }

    #[test]
    fn spans_without_a_text_field_count_joined_segments() {
        let mut f = frame(
            None,
            json!([
                {"type":"text","text":"1001 "},
                {"type":"mention","native":"1001","label":"","span":{"segment":1,"start":7,"end":9}},
                {"type":"text","text":"去1001吧"},
            ]),
        );
        redact(&mut f, &BTreeSet::from([0]), &mut BTreeSet::new());
        let saved = serde_json::to_value(&f).unwrap();
        // "1001 去1001吧": 7..9 lies inside the second number, which became the marker at 9..16.
        assert_eq!(
            saved["segments"][1]["span"],
            json!({"segment":1,"start":9,"end":16})
        );
        assert_eq!(moved(usize::MAX, &[(0, 1, 7)], true), usize::MAX);
    }

    fn texts(frame: &Frame) -> Vec<&str> {
        frame
            .segments
            .iter()
            .filter_map(|segment| match segment {
                Segment::Text { text } => Some(text.as_str()),
                _ => None,
            })
            .collect()
    }

    #[test]
    fn a_number_is_matched_in_the_joined_text() {
        let mention = json!({"type":"mention","native":"1001","label":""});
        // Split over two segments it is still the number; run into the next one it is another.
        let mut f = frame(
            None,
            json!([mention, {"type":"text","text":"问10"}, {"type":"text","text":"01，"},
                {"type":"text","text":"1001"}, {"type":"text","text":"2 和"}]),
        );
        redact(&mut f, &BTreeSet::from([0]), &mut BTreeSet::new());
        assert_eq!(
            texts(&f),
            [format!("问{MARKER}").as_str(), "，", "1001", "2 和"]
        );
        // With its own text, a mention between two segments keeps them apart in that text.
        let own = "😸1001[提及1001]2，10[提及Agent]01";
        let span = |start: usize, part: &str| json!({"segment":0,"start":start,"end":start+part.chars().count()});
        let mut f = frame(
            Some(own),
            json!([{"type":"text","text":"😸10"}, {"type":"text","text":"01"},
                {"type":"mention","native":"1001","label":"","span":span(5, "[提及1001]")},
                {"type":"text","text":"2，10"},
                {"type":"mention","native":"9","label":"","span":span(17, "[提及Agent]")},
                {"type":"text","text":"01"}]),
        );
        redact(&mut f, &BTreeSet::from([0]), &mut BTreeSet::new());
        let text = f.text.clone().unwrap();
        assert_eq!(
            text,
            format!("😸{MARKER}[提及{MARKER}]2，{MARKER}[提及Agent]")
        );
        assert_eq!(
            texts(&f),
            [
                format!("😸{MARKER}").as_str(),
                "",
                format!("2，{MARKER}").as_str(),
                ""
            ]
        );
        let shown: Vec<char> = text.chars().collect();
        let spans: Vec<String> = f
            .segments
            .iter()
            .filter_map(|segment| match segment {
                Segment::Mention {
                    span: Some(span), ..
                } => Some(shown[span.start..span.end].iter().collect()),
                _ => None,
            })
            .collect();
        assert_eq!(spans, [format!("[提及{MARKER}]"), "[提及Agent]".into()]);
        let mut sent = json!({"message":[{"type":"at","data":{"qq":"1001"}},{"type":"text","data":{"text":"10"}},
            {"type":"text","data":{"text":"01 1001"}},{"type":"text","data":{"text":"2"}},{"type":"face","data":{"id":"1001"}}]});
        assert!(redact_sent(&mut sent, &names(&["1001"]), false));
        assert_eq!(
            sent["message"],
            json!([{"type":"at","data":{"qq":MARKER}},{"type":"text","data":{"text":MARKER}},
                {"type":"text","data":{"text":" 1001"}},{"type":"text","data":{"text":"2"}},{"type":"face","data":{"id":"1001"}}])
        );
    }

    #[test]
    fn json_numbers_and_escaped_text_stay_valid() {
        let mut value =
            json!({"owner":1001,"keep":true,"near":10012,"note":"escaped \"1001\"","1001":[1001]});
        redact_json(&mut value, &names(&["1001"]));
        assert_eq!(
            value,
            json!({"owner":MARKER,"keep":true,"near":10012,"note":format!("escaped \"{MARKER}\""),MARKER:[MARKER]})
        );
    }

    #[test]
    fn a_sent_message_changes_only_when_it_mentions_the_person() {
        let n = names(&["1001"]);
        let mut plain = json!({"group_id":1001,"message":[{"type":"text","data":{"text":"1001"}}]});
        let before = plain.clone();
        assert!(!redact_sent(&mut plain, &n, false));
        assert_eq!(plain, before);
        let mut named = json!({"group_id":1001,"message":[{"type":"at","data":{"qq":"1001"}},
            {"type":"at","data":{"qq":"10012"}},{"type":"text","data":{"text":" 1001 好"}}]});
        assert!(redact_sent(&mut named, &n, false));
        assert_eq!(
            named,
            json!({"group_id":1001,"message":[{"type":"at","data":{"qq":MARKER}},
                {"type":"at","data":{"qq":"10012"}},{"type":"text","data":{"text":format!(" {MARKER} 好")}}]})
        );
    }
}
