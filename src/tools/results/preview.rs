//! What a result over its budget shows: whole entries first, then the first entry that did not fit, and one
//! read_result call for each place where something is left (upstream capabilities/results.py `_preview_result`).
use super::legacy::json_size;
use super::ordered::Node;
use serde_json::{Map, Value, json};

/// Where a stored value goes on: its path and the position in it, both as read_result takes them.
type Pending = Vec<(Vec<Value>, usize)>;

/// The execution facts that stay in sight beside a cut result.
const FACTS: [&str; 10] = [
    "status",
    "id",
    "run_id",
    "operation_id",
    "execution_id",
    "session_id",
    "event_id",
    "artifact_id",
    "pending",
    "executed",
];
/// The scalar facts of a command, a file, a drawing or a Work that stay in sight.
const PROGRESS: [&str; 41] = [
    "run_id",
    "peer_id",
    "device_id",
    "instance_id",
    "operation_id",
    "execution_id",
    "session_id",
    "permission_requests",
    "status",
    "pending",
    "exit_code",
    "cursor",
    "next_cursor",
    "output_offset",
    "output_lost",
    "truncated",
    "path",
    "version",
    "size",
    "offset",
    "next_offset",
    "offset_unit",
    "eof",
    "read_state",
    "binary",
    "artifact_id",
    "error",
    "retryable",
    "query_scope",
    "status_scope",
    "observed_at",
    "history_order",
    "history_items_view",
    "history_scope",
    "cursor_parameter",
    "history_available",
    "history_reason",
    "content_omitted",
    "cursor_direction",
    "source_scope",
    "id",
];

/// The entries of the largest list or object anywhere in a value.
pub(super) fn largest(node: &Node) -> usize {
    match node {
        Node::Array(items) => items
            .iter()
            .map(largest)
            .max()
            .unwrap_or(0)
            .max(items.len()),
        Node::Object(fields) => fields
            .iter()
            .map(|(_, value)| largest(value))
            .max()
            .unwrap_or(0)
            .max(fields.len()),
        Node::Scalar(_) => 0,
    }
}
/// The longest beginning of a text whose JSON form, without its quotes, has at most this many characters.
fn beginning(text: &str, room: usize) -> String {
    let mut used = 0;
    text.chars()
        .take_while(|c| {
            used += match c {
                '"' | '\\' | '\x08' | '\t' | '\n' | '\x0c' | '\r' => 2,
                '\0'..='\x1f' => 6,
                _ => 1,
            };
            used <= room
        })
        .collect()
}
fn below(path: &[Value], part: Value) -> Vec<Value> {
    let mut path = path.to_vec();
    path.push(part);
    path
}
fn cut(node: &Node, room: usize, items: Option<usize>, path: &[Value]) -> (Option<Value>, Pending) {
    let crowded = |node: &Node| items.is_some_and(|most| largest(node) > most);
    if node.size(room).is_some() && !crowded(node) {
        return (Some(node.value()), vec![]);
    }
    match node {
        Node::Scalar(Value::String(text)) => {
            let shown = beginning(text, room.saturating_sub(2));
            let count = shown.chars().count();
            let whole = shown.len() == text.len();
            let pending = if whole {
                vec![]
            } else {
                vec![(path.to_vec(), count)]
            };
            (Some(json!(shown)), pending)
        }
        Node::Scalar(_) => (None, vec![(path.to_vec(), 0)]),
        Node::Array(all) => {
            let (mut shown, mut used) = (Vec::new(), 2);
            for child in all {
                let gap = if shown.is_empty() { 0 } else { 2 };
                let size = room
                    .checked_sub(used + gap)
                    .and_then(|rest| child.size(rest));
                let full = items.is_some_and(|most| shown.len() >= most);
                let Some(size) = size.filter(|_| !full && !crowded(child)) else {
                    break;
                };
                shown.push(child.value());
                used += size + gap;
            }
            let mut pending = vec![];
            if shown.len() < all.len() {
                pending.push((path.to_vec(), shown.len()));
            }
            if shown.is_empty()
                && all.first().is_some_and(
                    |first| !matches!(first, Node::Scalar(value) if !value.is_string()),
                )
            {
                pending.push((below(path, json!(0)), 0));
            }
            (Some(Value::Array(shown)), pending)
        }
        Node::Object(fields) => {
            let (mut shown, mut used, mut pending) = (Map::new(), 2, vec![]);
            // The order read_result counts an object's keys in.
            for (key, child) in node.keys() {
                if items.is_some_and(|most| shown.len() >= most) {
                    break;
                }
                let added = json_size(&json!(key)) + if shown.is_empty() { 2 } else { 4 };
                let Some(rest) = room.checked_sub(used + added).filter(|rest| *rest > 0) else {
                    break;
                };
                let (Some(value), left) = cut(child, rest, items, &below(path, json!(key))) else {
                    break;
                };
                let size = json_size(&value);
                if size > rest {
                    break;
                }
                shown.insert(key.to_owned(), value);
                used += added + size;
                pending.extend(left);
            }
            if shown.len() < fields.len() {
                pending.push((path.to_vec(), shown.len()));
            }
            (Some(Value::Object(shown)), pending)
        }
    }
}
fn at<'a>(root: &'a Node, path: &[Value]) -> Option<&'a Node> {
    path.iter().try_fold(root, |node, part| match node {
        Node::Object(_) => node.get(part.as_str()?),
        Node::Array(items) => items.get(usize::try_from(part.as_u64()?).ok()?),
        Node::Scalar(_) => None,
    })
}

/// The cut form of `root`, `base` first. Everything in `base` stays, so a page smaller than that is exceeded.
pub(super) fn show(
    root: &Node,
    mut base: Value,
    budget: usize,
    items: Option<usize>,
    handle: Option<&str>,
) -> Value {
    if let Some(message) = base["message"].as_str().map(str::to_owned) {
        base["message"] = json!("");
        let room = budget.saturating_sub(json_size(&base));
        base["message"] = json!(beginning(&message, room));
    }
    base["data"] = json!({});
    let mut room = budget.saturating_sub(json_size(&base));
    loop {
        let (value, mut pending) = cut(root, room, items, &[]);
        let mut out = base.clone();
        let shown = value.unwrap_or_else(|| json!({}));
        let used = json_size(&shown);
        out["data"] = shown;
        // An entry larger than the page is begun at its own path, so that the list holds whole entries only.
        let first = pending
            .iter()
            .position(|(path, _)| path.last().is_some_and(Value::is_number));
        if let Some(index) = first {
            let path = pending[index].0.clone();
            let around = json_size(&json!({"path":path,"value":""}));
            if let Some(rest) = room.checked_sub(used + around).filter(|rest| *rest > 0)
                && let Some(entry) = at(root, &path)
            {
                let (value, left) = cut(entry, rest, items, &path);
                pending.retain(|(other, _)| *other != path);
                pending.extend(left);
                if let Some(value) = value {
                    out["preview"] = json!({"path":path,"value":value});
                }
            }
        }
        if let Some(handle) = handle
            && !pending.is_empty()
        {
            out["read_more"] = pending
                .into_iter()
                .map(|(path, at)| json!({"handle":handle,"path":path,"cursor":at.to_string()}))
                .collect();
        }
        let size = json_size(&out);
        if size <= budget || room == 0 {
            return out;
        }
        room = room.saturating_sub(size - budget);
    }
}

/// What a plugin's envelope holds, or the result itself.
fn body(payload: &Value) -> &Value {
    match &payload["data"] {
        data if payload["ok"] == true && data.is_object() => data,
        _ => payload,
    }
}
/// What stays in sight of any result, whatever is cut.
pub(super) fn envelope(tool: &str, payload: &Value) -> Value {
    let mut out = json!({});
    if payload["ok"] == false {
        for key in ["ok", "error", "message"] {
            out[key] = payload[key].clone();
        }
    }
    let body = body(payload);
    if payload["status"] == "unknown" || body["uncertain"] == true {
        out["status"] = json!("unknown");
    }
    for key in FACTS {
        if out.get(key).is_none() && !body[key].is_null() {
            out[key] = body[key].clone();
        }
    }
    if tool == "send"
        && let Some(parts) = body["parts"].as_array()
    {
        // Each delivered part keeps its real identity even when its text is cut.
        out["parts"] = parts
            .iter()
            .filter(|part| part.is_object())
            .map(|part| only(part, &["status", "event_id", "error"]))
            .collect();
    }
    for key in ["media_read", "media_error"] {
        if !payload[key].is_null() {
            out[key] = payload[key].clone();
        }
    }
    let progress = progress(tool, body);
    if progress
        .as_object()
        .is_some_and(|fields| !fields.is_empty())
    {
        out["progress"] = progress;
    }
    out
}
fn only(value: &Value, keys: &[&str]) -> Value {
    let fields = keys
        .iter()
        .filter_map(|key| Some(((*key).to_owned(), value.get(*key)?.clone())));
    Value::Object(fields.collect())
}
fn start(text: &str, characters: usize) -> (String, bool) {
    let shown: String = text.chars().take(characters).collect();
    let more = shown.len() < text.len();
    (shown, more)
}
fn previewed(out: &mut Value, content: &Value, characters: usize) {
    let (shown, more) = start(&content.to_string(), characters);
    out["content_preview"] = json!(shown);
    out["preview_truncated"] = json!(more);
}
/// How far a command, a file, a native session or a Work is, beside its cut text (upstream `_workspace_progress`).
fn progress(tool: &str, data: &Value) -> Value {
    const TOOLS: [&str; 12] = [
        "run_command",
        "read_command",
        "control_command",
        "get_environment",
        "computer",
        "browser",
        "view_file",
        "copy_file",
        "draw",
        "manage_task",
        "get_tasks",
        "wait",
    ];
    let mut out = json!({});
    if !TOOLS.contains(&tool) || !data.is_object() {
        return out;
    }
    for key in PROGRESS {
        let value = &data[key];
        let short = value
            .as_str()
            .is_none_or(|text| text.chars().count() <= 512);
        if (value.is_string() || value.is_number() || value.is_boolean()) && short {
            out[key] = value.clone();
        }
    }
    for key in ["latest_turn", "selected_turn", "latest_message"] {
        let Some(turn) = data[key].as_object() else {
            continue;
        };
        let (mut seen, mut content) = (json!({}), json!({}));
        for (name, value) in turn {
            match value {
                Value::String(text) => seen[name] = json!(start(text, 1000).0),
                Value::Number(_) | Value::Bool(_) => seen[name] = value.clone(),
                Value::Array(_) | Value::Object(_) => content[name] = value.clone(),
                Value::Null => {}
            }
        }
        if let Some(items) = content["items"].as_array() {
            // What was done last comes first, ahead of what the person asked.
            let mut acts: Vec<Value> = items
                .iter()
                .filter(|item| {
                    item.is_object()
                        && !matches!(item["type"].as_str(), Some("userMessage" | "reasoning"))
                })
                .cloned()
                .collect();
            seen["content_order"] = if turn.get("items_order") == Some(&json!("asc")) {
                acts.reverse();
                json!("desc")
            } else {
                turn.get("items_order").cloned().unwrap_or(json!("native"))
            };
            content["items"] = json!(acts);
        }
        if content.as_object().is_some_and(|fields| !fields.is_empty()) {
            previewed(&mut seen, &content, 1000);
        }
        out[key] = seen;
    }
    if tool == "get_tasks" && data["recent_activity"].is_array() {
        let mut work = only(
            data,
            &[
                "id",
                "status",
                "work_id",
                "progress_available",
                "progress_reason",
                "next_cursor",
            ],
        );
        let details = only(data, &["recent_activity", "note", "context_note"]);
        previewed(&mut work, &details, 1200);
        out["work"] = work;
    }
    if let Some(output) = data["output"].as_str().or(data["text"].as_str()) {
        let (shown, more) = start(output, 1000);
        out["output_preview"] = json!(shown);
        out["preview_truncated"] = json!(more);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn shown(value: &Value, budget: usize, items: Option<usize>) -> Value {
        let root: Node = serde_json::from_str(&value.to_string()).unwrap();
        let out = show(&root, json!({"truncated":true}), budget, items, Some("h"));
        assert!(json_size(&out) <= budget);
        out
    }

    #[test]
    fn whole_entries_come_first_and_the_next_one_is_named() {
        let events: Vec<Value> = (0..8)
            .map(|n| json!({"n":n,"text":"原".repeat(100)}))
            .collect();
        let out = shown(&json!({"events":events,"order":"oldest"}), 600, None);
        let seen = out["data"]["events"].as_array().unwrap();
        assert!(!seen.is_empty() && seen[..] == events[..seen.len()]);
        assert!(
            out["read_more"]
                .as_array()
                .unwrap()
                .contains(&json!({"handle":"h","path":["events"],"cursor":seen.len().to_string()}))
        );
    }

    #[test]
    fn an_entry_over_the_page_is_begun_at_its_own_path() {
        let value = json!({"sources":[{"body":"正文\n".repeat(900)}]});
        let out = shown(&value, 500, None);
        assert_eq!(out["data"], json!({"sources":[]}));
        assert_eq!(out["preview"]["path"], json!(["sources", 0]));
        let begun = out["preview"]["value"]["body"].as_str().unwrap();
        assert!(
            !begun.is_empty()
                && value["sources"][0]["body"]
                    .as_str()
                    .unwrap()
                    .starts_with(begun)
        );
        assert!(out["read_more"].as_array().unwrap().contains(&json!({
            "handle":"h","path":["sources",0,"body"],"cursor":begun.chars().count().to_string()})));
    }

    #[test]
    fn an_item_limit_never_passes_a_shortened_entry_off_as_whole() {
        let out = shown(&json!({"result":[{"rows":[1,2,3]}]}), 1200, Some(1));
        assert_eq!(out["data"], json!({"result":[]}));
        assert_eq!(out["preview"]["value"], json!({"rows":[1]}));
    }

    #[test]
    fn a_cut_native_turn_shows_its_last_act() {
        let turn = json!({"latest_turn":{"items_order":"asc","items":[
            {"type":"userMessage","content":"ASKED"},{"type":"commandExecution","command":"old"},
            {"type":"commandExecution","command":"latest"}]}});
        let shown = progress("get_tasks", &turn);
        let text = shown["latest_turn"]["content_preview"].as_str().unwrap();
        assert!(text.find("latest") < text.find("old") && !text.contains("ASKED"));
        assert_eq!(shown["latest_turn"]["content_order"], "desc");
    }
}
