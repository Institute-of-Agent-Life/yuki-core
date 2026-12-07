use crate::Result;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::HashSet;

#[derive(Serialize, Deserialize, Clone, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Mode {
    FunctionTool,
    TextJson,
    JsonSchema,
}
#[derive(Serialize, Deserialize, Clone)]
#[serde(deny_unknown_fields)]
pub struct Task {
    pub mode: Mode,
    pub schema: Value,
    #[serde(default)]
    pub validation_retries: u8,
}
#[derive(Serialize, Deserialize, Default)]
#[serde(deny_unknown_fields)]
pub struct Input {
    pub text: String,
    #[serde(default)]
    pub context: Vec<Value>,
    pub structured: Option<Task>,
}

fn function(name: &str, schema: Value) -> Value {
    json!({"type":"function","function":{"name":name,"parameters":schema}})
}
/// What a Task or a set of declarations adds to a Chat layout beside its turns.
pub fn frame(task: Option<&Task>, declarations: Vec<Value>) -> Value {
    match task {
        None => json!({"tools":declarations,"tool_choice":"auto"}),
        Some(task) => match task.mode {
            Mode::FunctionTool => json!({"tools":[function("emit_result", task.schema.clone())],
                "tool_choice":{"type":"function","function":{"name":"emit_result"}}}),
            Mode::JsonSchema => {
                json!({"response_format":{"type":"json_schema","json_schema":{"name":"result","strict":true,"schema":task.schema}}})
            }
            Mode::TextJson => json!({"response_format":{"type":"json_object"}}),
        },
    }
}
pub fn configure(body: &mut Value, task: Option<&Task>, declarations: Vec<Value>) {
    if let Value::Object(fields) = frame(task, declarations) {
        for (name, value) in fields {
            body[name] = value;
        }
    }
    if let Some(task) = task.filter(|task| task.mode == Mode::TextJson) {
        body["messages"].as_array_mut().unwrap().insert(1,json!({"role":"system","content":format!("Return one JSON object satisfying {}",task.schema)}));
    }
}
pub struct Turn {
    pub intents: Value,
    pub result: Value,
}
pub fn intent(id: &str, name: &str, arguments: Value) -> Value {
    // The caller validates the declaration saved with the request or composition.
    // get/put also need a string target to construct their internal operation.
    let (action, target) = if matches!(name, "get" | "put") {
        let Some(target) = arguments["target"].as_str() else {
            return super::tool_rejection::intent(
                id,
                name,
                arguments,
                super::tool_rejection::Rejection::InvalidToolArguments,
            );
        };
        (name, target)
    } else {
        ("external", name)
    };
    json!({"call_id":id,"action":action,"target":target,"payload":arguments})
}
pub fn validate_result(task: &Task, value: Value) -> Result<Value> {
    if !value.is_object() || !jsonschema::validator_for(&task.schema)?.is_valid(&value) {
        return Err("invalid structured result".into());
    }
    Ok(value)
}
pub fn decode(raw: &str, task: Option<&Task>) -> Result<Turn> {
    let body: Value = serde_json::from_str(raw)?;
    let choices = body["choices"]
        .as_array()
        .filter(|c| c.len() == 1)
        .ok_or("expected one complete choice")?;
    let choice = &choices[0];
    let message = &choice["message"];
    let finish = choice["finish_reason"]
        .as_str()
        .ok_or("missing finish reason")?;
    if !body["error"].is_null()
        || !message["refusal"].is_null()
        || message["role"] != "assistant"
        || !matches!(finish, "stop" | "tool_calls")
    {
        return Err("incomplete choice".into());
    }
    let calls = match &message["tool_calls"] {
        Value::Null => &[][..],
        Value::Array(items) => items.as_slice(),
        _ => return Err("invalid tool_calls".into()),
    };
    if (finish == "tool_calls") == calls.is_empty() {
        return Err("tool calls disagree with finish reason".into());
    }
    let content = match &message["content"] {
        Value::Null => "",
        Value::String(s) => s,
        _ => return Err("unsupported assistant content".into()),
    };
    let mut seen = HashSet::new();
    let mut intents = Vec::new();
    let mut emitted = None;
    for call in calls {
        let id = call["id"]
            .as_str()
            .filter(|id| !id.is_empty() && seen.insert(*id))
            .ok_or("missing or duplicate call id")?;
        if call["type"] != "function" {
            return Err("unknown call type".into());
        }
        let name = call["function"]["name"]
            .as_str()
            .ok_or("missing function name")?;
        let arguments = super::tool_rejection::arguments(
            call["function"]["arguments"]
                .as_str()
                .ok_or("invalid function arguments")?,
        );
        if let Some(task) = task {
            if task.mode != Mode::FunctionTool
                || name != "emit_result"
                || calls.len() != 1
                || !content.trim().is_empty()
            {
                return Err("unexpected structured tool or accompanying text".into());
            }
            emitted = Some(arguments);
            continue;
        }
        intents.push(intent(id, name, arguments));
    }
    let result = if let Some(task) = task {
        let value = if task.mode == Mode::FunctionTool {
            emitted.ok_or("missing emit_result")?
        } else {
            serde_json::from_str(content)?
        };
        validate_result(task, value)?
    } else {
        message.clone()
    };
    Ok(Turn {
        intents: Value::Array(intents),
        result,
    })
}

pub fn usage(raw: &str) -> Value {
    let v = serde_json::from_str::<Value>(raw).unwrap_or(Value::Null);
    let mut usage = serde_json::Map::new();
    for (name, val) in [
        ("input", &v["usage"]["prompt_tokens"]),
        ("output", &v["usage"]["completion_tokens"]),
        ("total", &v["usage"]["total_tokens"]),
        (
            "cache",
            v["usage"]["prompt_tokens_details"]
                .get("cached_tokens")
                .unwrap_or(&v["usage"]["prompt_cache_hit_tokens"]),
        ),
        (
            "reasoning",
            &v["usage"]["completion_tokens_details"]["reasoning_tokens"],
        ),
    ] {
        if let Some(n) = val.as_i64().filter(|n| *n >= 0) {
            usage.insert(name.into(), json!(n));
        }
    }
    if usage.is_empty() {
        Value::Null
    } else {
        Value::Object(usage)
    }
}
