//! What an answer cut at its output limit still says. The turn does not go on from it; whoever looks at
//! the paid request gets it marked as incomplete (oracle `ChatResponse.status`).

use super::chat;
use serde_json::{Value, json};

/// The partial answer in `raw`, or nothing when it was not cut at its limit.
pub(crate) fn read(raw: &str) -> Option<Value> {
    let body: Value = serde_json::from_str(raw).ok()?;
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

fn joined(blocks: &Value, words: fn(&Value) -> Option<&str>) -> Value {
    let said: String = blocks
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(words)
        .collect();
    json!(said.trim())
}

/// Every item of the list `name` of every block.
fn gathered(blocks: &Value, name: &str) -> Value {
    blocks
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|block| block[name].as_array())
        .flatten()
        .cloned()
        .collect()
}

#[cfg(test)]
mod tests {
    use super::read;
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
            let partial = read(&body.to_string()).unwrap();
            assert_eq!(partial["content"], "part");
            assert_eq!(partial["status"], "incomplete");
        }
        let whole = json!({"choices":[{"finish_reason":"stop","message":{"content":"all"}}]});
        assert!(read(&whole.to_string()).is_none());
        assert!(read("not json").is_none());
    }
}
