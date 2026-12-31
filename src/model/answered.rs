//! What a paid answer that a turn does not go on from still says, for whoever inspects its request
//! (oracle `ChatResponse`: `status`, `incomplete_reason` and `native_tool_events`).

use super::chat;
use serde_json::{Value, json};
use std::collections::HashSet;

/// The unfinished answer in `raw`: one cut at its output limit, or one that names two calls alike,
/// which nobody can run. Nothing when it is neither.
pub(crate) fn incomplete(raw: &str) -> Option<Value> {
    let body: Value = serde_json::from_str(raw).ok()?;
    if twice(&body) {
        return Some(json!({"status":"incomplete","incomplete_reason":"duplicate_tool_call_id"}));
    }
    let choice = &body["choices"][0];
    let candidate = &body["candidates"][0];
    let (content, reasoning, citations) = if choice["finish_reason"] == "length" {
        let message = &choice["message"];
        let read = chat::read(message, chat::said(&message["content"])?);
        (
            read["content"].clone(),
            read["reasoning_content"].clone(),
            read["citations"].clone(),
        )
    } else if body["stop_reason"] == "max_tokens" {
        let blocks = &body["content"];
        (
            joined(blocks, |block| block["text"].as_str()),
            joined(blocks, |block| block["thinking"].as_str()),
            gathered(blocks, "citations"),
        )
    } else if candidate["finishReason"] == "MAX_TOKENS" {
        let parts = &candidate["content"]["parts"];
        (
            joined(parts, |part| {
                part["text"].as_str().filter(|_| part["thought"] != true)
            }),
            joined(parts, |part| {
                part["text"].as_str().filter(|_| part["thought"] == true)
            }),
            candidate["groundingMetadata"]["groundingChunks"].clone(),
        )
    } else if body["status"] == "incomplete"
        && body["incomplete_details"]["reason"] == "max_output_tokens"
    {
        let parts = gathered(&body["output"], "content");
        (
            joined(&parts, |part| {
                part["text"]
                    .as_str()
                    .filter(|_| part["type"] == "output_text")
            }),
            Value::Null,
            gathered(&parts, "annotations"),
        )
    } else {
        return None;
    };
    Some(
        json!({"status":"incomplete","incomplete_reason":"max_output_tokens","content":content,
        "reasoning_content":reasoning,"citations":citations}),
    )
}

/// Whether two calls of the answer have one name. Chat Completions answers like that are refused whole.
fn twice(body: &Value) -> bool {
    let mut seen = HashSet::new();
    let calls = items(&body["output"])
        .filter(|item| item["type"] == "function_call")
        .map(|item| &item["call_id"])
        .chain(
            items(&body["content"])
                .filter(|block| block["type"] == "tool_use")
                .map(|block| &block["id"]),
        )
        .chain(
            items(&body["candidates"][0]["content"]["parts"])
                .map(|part| &part["functionCall"]["id"]),
        );
    calls
        .filter_map(Value::as_str)
        .any(|name| !seen.insert(name))
}

/// The searches the provider made itself for this answer: what each asked and how it ended.
pub(crate) fn searches(raw: &str) -> Vec<Value> {
    let body: Value = serde_json::from_str(raw).unwrap_or_default();
    let parts = &body["candidates"][0]["content"]["parts"];
    let mut made = Vec::new();
    for item in items(&body["output"]).filter(|item| item["type"] == "web_search_call") {
        // A status nobody knows is a search that is not known to have ended (oracle NativeToolStatus).
        let status = item["status"]
            .as_str()
            .filter(|status| matches!(*status, "completed" | "failed" | "searching"))
            .unwrap_or("in_progress");
        made.push(json!({"id":item["id"],"query":item["action"]["query"],"status":status}));
    }
    for block in items(&body["content"]).filter(|block| block["type"] == "server_tool_use") {
        let found = items(&body["content"]).find(|other| other["tool_use_id"] == block["id"]);
        let status = found.map_or("in_progress", |found| {
            if found["content"].is_array() {
                "completed"
            } else if found["content"].is_object() {
                "failed"
            } else {
                "in_progress"
            }
        });
        made.push(json!({"id":block["id"],"query":block["input"]["query"],"status":status}));
    }
    for call in items(parts).map(|part| &part["toolCall"]) {
        if call.is_null() {
            continue;
        }
        let done = items(parts).any(|part| part["toolResponse"]["id"] == call["id"]);
        made.push(json!({"id":call["id"],"query":call["args"]["queries"][0],
            "status":if done {"completed"} else {"in_progress"}}));
    }
    made
}

/// How many searches the provider reports for this answer and how many pages it cites, counted as upstream
/// counts `native_tool_events` and `citations`. `native` says whether the request offered the search.
pub(crate) fn counted(raw: &str, native: bool) -> (usize, usize) {
    let body: Value = serde_json::from_str(raw).unwrap_or_default();
    let choice = &body["choices"][0];
    let candidate = &body["candidates"][0];
    if choice.is_object() {
        let pages = noted(&choice["message"]["annotations"]);
        let searched = native && pages > 0 && choice["finish_reason"] != "length";
        return (usize::from(searched), pages);
    }
    if candidate.is_object() {
        let grounding = &candidate["groundingMetadata"];
        let pages = items(&grounding["groundingChunks"])
            .filter(|chunk| page(&chunk["web"]["uri"]))
            .count();
        let made = items(&candidate["content"]["parts"])
            .filter(|part| part["toolResponse"].is_object())
            .count();
        let asked = items(&grounding["webSearchQueries"]).any(Value::is_string);
        let told = usize::from(native && (asked || pages > 0));
        return (made.max(told), pages);
    }
    let mut pages = 0;
    for block in items(&body["content"]) {
        pages += items(&block["citations"])
            .filter(|cited| cited["type"] == "web_search_result_location" && page(&cited["url"]))
            .count();
        if block["type"] == "web_search_tool_result" {
            pages += items(&block["content"])
                .filter(|found| found["type"] == "web_search_result" && page(&found["url"]))
                .count();
        }
    }
    for item in items(&body["output"]) {
        if item["type"] == "web_search_call" {
            let listed = Some(&item["action"]["sources"]).filter(|sources| sources.is_array());
            pages += items(listed.unwrap_or(&item["result"]))
                .filter(|source| page(&source["url"]) || page(&source["link"]))
                .count();
        } else if item["type"] == "message" {
            pages += items(&item["content"])
                .map(|part| noted(&part["annotations"]))
                .sum::<usize>();
        }
    }
    (searches(raw).len(), pages)
}

/// The annotations that cite a page.
fn noted(annotations: &Value) -> usize {
    items(annotations)
        .filter(|note| note["type"] == "url_citation" || note["url_citation"].is_object())
        .filter(|note| {
            let source = note.get("url_citation").unwrap_or(note);
            ["url", "source_url"]
                .iter()
                .any(|name| source[*name].as_str().is_some_and(|url| !url.is_empty()))
        })
        .count()
}

fn page(url: &Value) -> bool {
    url.as_str()
        .is_some_and(|url| url.starts_with("https://") || url.starts_with("http://"))
}

fn items(list: &Value) -> impl Iterator<Item = &Value> {
    list.as_array().into_iter().flatten()
}

fn joined(blocks: &Value, words: fn(&Value) -> Option<&str>) -> Value {
    let said: String = items(blocks).filter_map(words).collect();
    json!(said.trim())
}

/// Every item of the list `name` of every block.
fn gathered(blocks: &Value, name: &str) -> Value {
    items(blocks)
        .filter_map(|block| block[name].as_array())
        .flatten()
        .cloned()
        .collect()
}

#[cfg(test)]
mod tests {
    use super::{counted, incomplete, searches};
    use serde_json::json;

    #[test]
    fn an_answer_cut_at_its_limit_is_read_as_incomplete_in_each_protocol() {
        for body in [
            json!({"choices":[{"finish_reason":"length","message":{"content":[{"type":"text","text":"part"}]}}]}),
            json!({"stop_reason":"max_tokens","content":[{"type":"text","text":"part"}]}),
            json!({"candidates":[{"finishReason":"MAX_TOKENS","content":{"parts":[
                {"text":"private","thought":true},{"text":"part"}]}}]}),
            json!({"status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"output":[
                {"type":"message","content":[{"type":"output_text","text":"part"}]}]}),
        ] {
            let partial = incomplete(&body.to_string()).unwrap();
            assert_eq!(partial["content"], "part");
            assert_eq!(partial["status"], "incomplete");
        }
        let whole = json!({"choices":[{"finish_reason":"stop","message":{"content":"all"}}]});
        assert!(incomplete(&whole.to_string()).is_none());
        assert!(incomplete("not json").is_none());
    }

    #[test]
    fn searches_and_cited_pages_are_counted_in_each_protocol() {
        let url = "https://example.org/a";
        let note = json!({"type":"url_citation","url":url});
        for (body, found) in [
            (
                json!({"choices":[{"finish_reason":"stop","message":{"annotations":[note]}}]}),
                (1, 1),
            ),
            (
                json!({"candidates":[{"groundingMetadata":{"webSearchQueries":["q"],
                "groundingChunks":[{"web":{"uri":url}},{"web":{"uri":"file:///x"}}]}}]}),
                (1, 1),
            ),
            (
                json!({"content":[{"type":"server_tool_use","id":"s","input":{"query":"q"}},
                {"type":"web_search_tool_result","tool_use_id":"s","content":[{"type":"web_search_result","url":url}]},
                {"type":"text","citations":[{"type":"web_search_result_location","url":url}]}]}),
                (1, 2),
            ),
            (
                json!({"output":[{"type":"web_search_call","id":"s","action":{"sources":[{"url":url}]}},
                {"type":"message","content":[{"type":"output_text","annotations":[note]}]}]}),
                (1, 2),
            ),
            (json!({"choices":[{"message":{"content":"none"}}]}), (0, 0)),
        ] {
            assert_eq!(counted(&body.to_string(), true), found, "{body}");
        }
    }

    #[test]
    fn two_calls_of_one_name_are_incomplete_and_a_search_beside_them_is_told() {
        let body = json!({"output":[
            {"type":"web_search_call","id":"s","status":"completed","action":{"query":"audit"}},
            {"type":"function_call","call_id":"same"},{"type":"function_call","call_id":"same"}]})
        .to_string();
        assert_eq!(
            incomplete(&body).unwrap()["incomplete_reason"],
            "duplicate_tool_call_id"
        );
        assert_eq!(
            searches(&body),
            [json!({"id":"s","query":"audit","status":"completed"})]
        );
        assert!(searches("not json").is_empty());
    }
}
