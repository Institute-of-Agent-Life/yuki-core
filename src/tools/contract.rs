//! Tool contract 42: the 29 built-in model tools, their one-key targets, the pre-dispatch rules the
//! schema cannot express, and the shape a model reads back. The declarations are the upstream main
//! definitions extracted by ci/v4/tool_contract.py; nothing here restates a schema.
use super::registry::Tool;
use serde_json::{Map, Value, json};
use std::sync::LazyLock;

static CONTRACT: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("contract-42.json")).expect("pinned tool contract 42")
});

macro_rules! builtins {
    ($($variant:ident => $name:literal),* $(,)?) => {
        #[derive(Clone, Copy, Debug, PartialEq, Eq)]
        pub enum Builtin { $($variant),* }
        impl Builtin {
            pub const ALL: [Builtin; 29] = [$(Builtin::$variant),*];
            pub fn name(self) -> &'static str {
                match self { $(Builtin::$variant => $name),* }
            }
            pub fn from_name(name: &str) -> Option<Self> {
                match name { $($name => Some(Builtin::$variant),)* _ => None }
            }
        }
    };
}
builtins! {
    Send => "send", RecallMessage => "recall_message", ReadChat => "read_chat",
    FindContacts => "find_contacts", GetMembers => "get_members",
    SearchMemory => "search_memory", SaveMemory => "save_memory", EditMemory => "edit_memory",
    SetShortNote => "set_short_note", WebSearch => "web_search", ReadWebpage => "read_webpage",
    ViewFile => "view_file", CopyFile => "copy_file", ReadResult => "read_result",
    RunCommand => "run_command", ReadCommand => "read_command", ControlCommand => "control_command",
    GetEnvironment => "get_environment", Computer => "computer", Browser => "browser",
    GetTasks => "get_tasks", ManageTask => "manage_task", StartSubtask => "start_subtask",
    MessageTask => "message_task", Wait => "wait", GetSchedules => "get_schedules",
    ManageSchedule => "manage_schedule", Yuki => "yuki", Draw => "draw",
}

impl Builtin {
    /// Web tools are declared only where the deployment configures web; the rest always are.
    pub fn web(self) -> bool {
        matches!(self, Builtin::WebSearch | Builtin::ReadWebpage)
    }
    /// The Manager method a sandbox tool runs as (upstream MODEL_TOOL_RPC_METHODS).
    pub fn method(self) -> Option<Method> {
        Some(match self {
            Builtin::RunCommand => Method::Exec,
            Builtin::ReadCommand => Method::Read,
            Builtin::ControlCommand => Method::Control,
            Builtin::GetEnvironment => Method::Environment,
            Builtin::Computer => Method::Computer,
            Builtin::Browser => Method::Browser,
            _ => return None,
        })
    }
    fn spec(self) -> &'static Value {
        CONTRACT["tools"]
            .as_array()
            .and_then(|tools| tools.iter().find(|t| t["name"] == self.name()))
            .expect("every built-in is in the pinned contract")
    }
    pub fn declaration(self) -> Tool {
        let spec = self.spec();
        Tool {
            name: self.name().into(),
            description: spec["description"].as_str().unwrap_or_default().into(),
            schema: spec["parameters"].clone(),
            // Only reads may share a batch; every effect keeps its call order.
            parallel_read: matches!(
                spec["effect"].as_str(),
                Some("read_state" | "external_read")
            ),
            cacheable: spec["result_cacheable"] == true,
            provider: None,
            _code_direct: None,
        }
    }
}

/// A Manager method a built-in runs as. Its RPC name is the plugin SDK's, kept at that boundary.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Method {
    Exec,
    Read,
    Control,
    Environment,
    Computer,
    Browser,
    /// copy_file in every direction (upstream workspace_copy).
    Copy,
    /// view_file of a file on the owner's computer (upstream workspace_media_read).
    MediaRead,
}
impl Method {
    const ALL: [Method; 8] = [
        Method::Exec,
        Method::Read,
        Method::Control,
        Method::Environment,
        Method::Computer,
        Method::Browser,
        Method::Copy,
        Method::MediaRead,
    ];
    pub fn rpc(self) -> &'static str {
        match self {
            Method::Exec => "terminal_exec",
            Method::Read => "terminal_read",
            Method::Control => "terminal_control",
            Method::Environment => "environment_status",
            Method::Computer => "computer_action",
            Method::Browser => "browser_action",
            Method::Copy => "workspace_copy",
            Method::MediaRead => "workspace_media_read",
        }
    }
    pub fn from_rpc(name: &str) -> Option<Self> {
        Self::ALL.into_iter().find(|m| m.rpc() == name)
    }
}

/// A plugin method that a built-in runs as is a binding, never a declaration of its own.
pub fn is_method(name: &str) -> bool {
    Method::from_rpc(name).is_some()
        || matches!(name, AGENT_CONTROL | PAGE_READER | STICKER_CATALOG)
}
/// The connector tool a delegation record's controls are written out through.
pub const AGENT_CONTROL: &str = "agent_control";
/// Private RPC behind the public read_webpage declaration.
pub const PAGE_READER: &str = "webpage_read";
/// The sticker plugin's private tool: the Host asks it to collect, pick and index. Never offered.
pub const STICKER_CATALOG: &str = "sticker_catalog";

/// Names an earlier surface declared. They stay reserved: no plugin may register one and the
/// model is never offered one, though durable records keep them. The Manager methods above are
/// reserved the same way, as bindings.
pub const RETIRED: [&str; 33] = [
    "send_message",
    "web_read",
    "recall_own_message",
    "query_chat_history",
    "find_conversations",
    "get_group_members",
    "read_memory",
    "memory_change",
    "update_short_state",
    "workspace_inspect",
    "inspect_conversation_attachment",
    "save_conversation_attachment_to_workspace",
    "read_tool_artifact",
    "task_control",
    "subagent_start",
    "subagent_control",
    "automation_query",
    "automation_manage",
    "external_agent",
    "use_coding_agent",
    "get_coding_agents",
    "local_device",
    "run_python",
    "environment_service",
    "execute_code",
    "lookup_tools",
    "get_my_capabilities",
    "time_get_current",
    "history_query",
    "history_directory",
    "get",
    "put",
    "complete",
];
pub fn retired(name: &str) -> bool {
    name.eq_ignore_ascii_case("tavily_search") || RETIRED.contains(&name)
}

/// A refusal decided before dispatch: nothing ran, so nothing may have taken effect.
#[derive(Clone, Debug, PartialEq)]
pub struct Refusal {
    pub error: String,
    pub message: String,
    /// What there is to choose from, by its own keys.
    pub choices: Value,
}
impl Refusal {
    pub fn new(error: &str, message: impl Into<String>) -> Self {
        Self {
            error: error.into(),
            message: message.into(),
            choices: Value::Null,
        }
    }
    pub fn result(&self) -> Value {
        let mut out =
            json!({"error":self.error,"message":self.message,"executed":false,"dispatched":false});
        for (key, value) in self.choices.as_object().into_iter().flatten() {
            out[key] = value.clone();
        }
        out
    }
}
impl std::fmt::Display for Refusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.error)
    }
}
impl std::error::Error for Refusal {}

/// The one key a target object carries; the schema has already bounded it to exactly one.
#[derive(Clone, Debug, PartialEq)]
pub enum Target {
    Person(String),
    Space(String),
    Conversation(String),
    Binding(String),
    Operation(String),
    Myself,
}
impl Target {
    pub fn parse(value: &Value) -> Result<Option<Self>, Refusal> {
        let Some(map) = value.as_object() else {
            return if value.is_null() {
                Ok(None)
            } else {
                Err(Refusal::new(
                    "tool_input_validation_failed",
                    "参数 target：须且只能给出一个键",
                ))
            };
        };
        let [(key, id)] = map.iter().collect::<Vec<_>>()[..] else {
            return Err(Refusal::new(
                "tool_input_validation_failed",
                "参数 target：须且只能给出一个键",
            ));
        };
        let text = || {
            id.as_str()
                .map(str::to_owned)
                .filter(|s| !s.trim().is_empty())
        };
        Ok(Some(match (key.as_str(), text()) {
            ("self", _) if id == &Value::Bool(true) => Target::Myself,
            ("person_id", Some(v)) => Target::Person(v),
            ("space_id", Some(v)) => Target::Space(v),
            ("conversation_id", Some(v)) => Target::Conversation(v),
            ("binding_id", Some(v)) => Target::Binding(v),
            ("operation_id", Some(v)) => Target::Operation(v),
            _ => {
                return Err(Refusal::new(
                    "tool_input_validation_failed",
                    format!("参数 target：不接受参数 {key}"),
                ));
            }
        }))
    }
}

/// Rules the frozen schema cannot state: times carry a zone, a sandbox cursor is the string a
/// result returned, and a file has exactly one source.
pub fn precheck(name: &str, args: &Value) -> Option<Refusal> {
    let tool = Builtin::from_name(name)?;
    for key in ["since", "until", "deadline"] {
        if let Some(text) = args.get(key).and_then(Value::as_str)
            && chrono::DateTime::parse_from_rfc3339(text).is_err()
        {
            return Some(Refusal::new(
                "time_requires_timezone",
                format!("参数 {key}：须为带时区的 ISO-8601 时间"),
            ));
        }
    }
    if let (Some(since), Some(until)) = (args["since"].as_str(), args["until"].as_str())
        && let (Ok(a), Ok(b)) = (
            chrono::DateTime::parse_from_rfc3339(since),
            chrono::DateTime::parse_from_rfc3339(until),
        )
        && b <= a
    {
        return Some(Refusal::new(
            "invalid_time_range",
            "参数 until：须晚于 since（until 不含）",
        ));
    }
    if tool.method().is_some()
        && let Some(cursor) = args.get("cursor")
        && !cursor
            .as_str()
            .is_some_and(|c| !c.is_empty() && c.bytes().all(|b| b.is_ascii_digit()))
    {
        return Some(Refusal::new(
            "invalid_cursor",
            format!("{} 使用上一次结果返回的 next_cursor 原值", "cursor"),
        ));
    }
    match tool {
        Builtin::CopyFile | Builtin::ViewFile => super::copy::source(args).err(),
        Builtin::Send => args
            .get("file")
            .and_then(|file| super::copy::source(file).err()),
        _ => None,
    }
}

/// What the model reads back from a call to `tool`: business data on success; one failure shape,
/// with status unknown where an effect may already have happened. Execution facts stay in the
/// receipt.
pub fn model_payload(tool: &str, receipt: &Value) -> Value {
    if receipt["state"] == "failed"
        && let Some(told) = command_failure(tool, &receipt["result"])
    {
        return told;
    }
    let own = Builtin::from_name(tool).is_none();
    let inside;
    let receipt = if own {
        inside = opened(receipt);
        &inside
    } else {
        receipt
    };
    let mut data = payload(receipt);
    if receipt["state"] == "confirmed" {
        present(tool, &mut data);
    } else if commands(Builtin::from_name(tool))
        && let Some(detail) = data.get_mut("data").and_then(Value::as_object_mut)
    {
        detail.remove("admitted");
        detail.remove("manager");
    }
    data
}
/// A plugin's own tool answers in its envelope, {"ok","data","error"}; the model reads what is inside: the data
/// itself, or beside what went wrong (upstream results.py `model_payload`).
fn opened(receipt: &Value) -> Value {
    let mut out = receipt.clone();
    let Some(map) = receipt["result"].as_object().filter(|map| {
        map.get("ok").is_some_and(Value::is_boolean)
            && map
                .keys()
                .all(|k| matches!(k.as_str(), "ok" | "data" | "error"))
    }) else {
        return out;
    };
    let data = map.get("data").cloned().unwrap_or(Value::Null);
    if map["ok"] == true && receipt["state"] == "confirmed" {
        out["result"] = data;
    } else if receipt["state"] != "confirmed" {
        let mut told = match data {
            Value::Object(fields) => fields,
            Value::Null => Map::new(),
            Value::String(text) if text.is_empty() => Map::new(),
            other => Map::from_iter([("result".to_owned(), other)]),
        };
        told.remove("ok");
        told.insert(
            "error".into(),
            map.get("error").cloned().unwrap_or(Value::Null),
        );
        out["result"] = Value::Object(told);
    }
    out
}
/// Command receipt bookkeeping the model never reads (upstream _COMMAND_INTERNAL).
const COMMAND_INTERNAL: [&str; 12] = [
    "manager",
    "run_id",
    "request_id",
    "state_sequence",
    "admitted",
    "cursor",
    "output_offset",
    "completion",
    "retryable",
    "uncertain",
    "pending",
    "error",
];
fn commands(builtin: Option<Builtin>) -> bool {
    matches!(
        builtin,
        Some(Builtin::RunCommand | Builtin::ReadCommand | Builtin::ControlCommand)
    )
}
/// Upstream command_view: the run is `id`, a pending run is running, bookkeeping stays out.
fn command_view(map: &mut Map<String, Value>) {
    let run = map.get("run_id").and_then(Value::as_str).map(str::to_owned);
    let pending = map.get("pending") == Some(&Value::Bool(true));
    map.retain(|k, v| !v.is_null() && !COMMAND_INTERNAL.contains(&k.as_str()));
    if let Some(run) = run {
        map.entry("id").or_insert(json!(run));
    }
    if pending {
        map.entry("status").or_insert(json!("running"));
    }
    if let Some(cursor) = map.get_mut("next_cursor")
        && let Some(n) = cursor.as_i64()
    {
        *cursor = json!(n.to_string());
    }
}
/// An answer with an error that is about a known run (upstream _command_detail): how the run ended when it
/// did, else only that this call failed. Nothing here says that the command did not run.
fn command_failure(tool: &str, result: &Value) -> Option<Value> {
    let builtin = Builtin::from_name(tool).filter(|b| commands(Some(*b)))?;
    let mut data = result["data"].as_object()?.clone();
    if !data.get("run_id").is_some_and(Value::is_string) {
        return None;
    }
    let error = result["error"].as_str().filter(|e| !e.is_empty())?;
    let ended = data.get("pending") != Some(&Value::Bool(true))
        && matches!(
            data.get("status").and_then(Value::as_str),
            Some("succeeded" | "failed" | "cancelled")
        );
    let said = data.remove("message");
    let message = match said.as_ref().and_then(Value::as_str) {
        _ if ended => format!(
            "命令已经结束：{}",
            match error {
                "timeout" => "超过 timeout_seconds 设的时限，被停止",
                "cancelled" => "被取消",
                "cancelled_before_launch" => "启动前被取消，没有执行",
                "environment_restored" => "环境还原或重建，运行中断",
                "environment_recreated" => "环境重启或重建，运行中断",
                "environment_stopped" => "环境停止，运行中断",
                other => other,
            }
        ),
        Some(said) => said.to_owned(),
        None if builtin == Builtin::ReadCommand => "这次读取没有结果，不代表原命令失败".to_owned(),
        None if builtin == Builtin::ControlCommand => "控制没有执行".to_owned(),
        None => "执行没有完成".to_owned(),
    };
    command_view(&mut data);
    data.insert("ok".into(), json!(false));
    data.insert("error".into(), json!(error));
    data.insert("message".into(), json!(message));
    Some(Value::Object(data))
}
/// A domain result keeps its own page position; the contract hands the model an opaque string
/// it passes back unchanged as cursor.
fn present(tool: &str, data: &mut Value) {
    let builtin = Builtin::from_name(tool);
    // A Manager answers in the plugin envelope; a built-in it backs reads as the data inside.
    if builtin.is_some_and(|b| {
        b.method().is_some()
            || matches!(
                b,
                Builtin::CopyFile | Builtin::ViewFile | Builtin::ReadWebpage
            )
    }) && success(data)
    {
        *data = data["data"].take();
    }
    let Some(map) = data.as_object_mut() else {
        return;
    };
    if commands(builtin) {
        command_view(map);
    }
    if builtin == Some(Builtin::ReadResult) {
        let next = map.get("next_offset").and_then(Value::as_u64);
        // The model reads pages by cursor; where the archive keeps them is not its concern.
        map.retain(|key, _| {
            !matches!(
                key.as_str(),
                "provider_id"
                    | "tool_name"
                    | "logical_root"
                    | "offset"
                    | "offset_unit"
                    | "next_offset"
                    | "available_operations"
                    | "mode"
            )
        });
        if let Some(n) = next {
            map.insert("next_cursor".into(), json!(n.to_string()));
        }
    }
    if let Some(cursor) = map.get_mut("next_cursor")
        && let Some(n) = cursor.as_i64()
    {
        *cursor = json!(n.to_string());
    }
}
/// A success envelope as settle validated it: ok, an object of data, and no error, which a plugin
/// may also send as an empty string.
fn success(data: &Value) -> bool {
    data.as_object().is_some_and(|m| {
        m.get("ok") == Some(&Value::Bool(true))
            && m.get("data").is_some_and(Value::is_object)
            && m.get("error")
                .is_none_or(|e| e.is_null() || e.as_str() == Some(""))
            && m.keys()
                .all(|k| matches!(k.as_str(), "ok" | "data" | "error"))
    })
}
fn payload(receipt: &Value) -> Value {
    let result = &receipt["result"];
    match receipt["state"].as_str() {
        Some("confirmed") => match result {
            Value::Object(map) => {
                let data: Map<String, Value> = map
                    .iter()
                    .filter(|(_, v)| !v.is_null())
                    .map(|(k, v)| (k.clone(), v.clone()))
                    .collect();
                if data.is_empty() {
                    json!({"ok":true})
                } else {
                    Value::Object(data)
                }
            }
            Value::Null => json!({"ok":true}),
            Value::String(s) if s.is_empty() => json!({"ok":true}),
            other => json!({"result":other}),
        },
        Some("failed") => failure(result, false),
        Some("unknown") => failure(result, true),
        _ => receipt.clone(),
    }
}
fn failure(result: &Value, unknown: bool) -> Value {
    let raw = result["error"].as_str().unwrap_or("");
    let coded = !raw.is_empty()
        && raw.len() <= 64
        && raw
            .bytes()
            .all(|b| b == b'_' || b.is_ascii_lowercase() || b.is_ascii_digit());
    let error = if coded {
        raw
    } else if unknown {
        "effect_unknown"
    } else {
        "tool_failed"
    };
    // A plugin's failure envelope has no message of its own; its data may carry one.
    let message = result["message"]
        .as_str()
        .or_else(|| result["data"]["message"].as_str())
        .map(str::to_owned)
        .or_else(|| (!coded && !raw.is_empty()).then(|| raw.to_owned()))
        .unwrap_or_else(|| {
            if unknown {
                "结果未知，可能已经生效；不要重复执行，先核对。".into()
            } else {
                "工具执行失败".into()
            }
        });
    let mut out = json!({"ok":false,"error":error,"message":message});
    if unknown {
        out["status"] = json!("unknown");
    }
    if result["invalid_call"] == true {
        out["executed"] = json!(false);
    }
    if let Some(map) = result.as_object() {
        for (key, value) in map {
            if !value.is_null()
                && !matches!(
                    key.as_str(),
                    "error" | "message" | "executed" | "dispatched" | "invalid_call"
                )
                && out.get(key).is_none()
            {
                out[key] = value.clone();
            }
        }
    }
    out
}

/// Exercise the exact compiled declarations and pre-dispatch parsers. No service is started.
#[cfg(test)]
#[test]
#[ignore = "CORE-063 supplies all field witnesses from the pinned source"]
fn contract_field_witnesses() {
    use std::{env, fs, path::PathBuf};

    let dir = PathBuf::from(env::var_os("YUKI_FIELD_CASES").unwrap());
    let samples: Value =
        serde_json::from_slice(&fs::read(dir.join("cases.json")).unwrap()).unwrap();
    let mut readings = Map::new();
    for tool in Builtin::ALL {
        let name = tool.name();
        let validator = jsonschema::validator_for(&tool.declaration().schema).unwrap();
        for (key, case) in samples[name].as_object().unwrap() {
            let input = &case["input"];
            assert!(validator.is_valid(input), "{key}: {input}");
            for (reason, bad) in case["invalid"].as_object().unwrap() {
                assert!(!validator.is_valid(bad), "{key} accepted {reason}: {bad}");
            }
            let result = crate::tools::lower::lower(tool, input);
            let parsed = match result {
                Ok(_) => json!({"accepted":true}),
                Err(e) => json!({"accepted":false,"reason":e.error}),
            };
            assert!(readings.insert(key.clone(), parsed).is_none());
        }
    }
    fs::write(
        dir.join("parsing.json"),
        serde_json::to_vec(&readings).unwrap(),
    )
    .unwrap();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_pinned_contract_declares_29_distinct_tools() {
        let names: Vec<_> = CONTRACT["tools"]
            .as_array()
            .unwrap()
            .iter()
            .map(|t| t["name"].as_str().unwrap())
            .collect();
        assert_eq!(names.len(), 29);
        for b in Builtin::ALL {
            assert_eq!(Builtin::from_name(b.name()), Some(b));
            assert!(names.contains(&b.name()));
        }
        assert_eq!(CONTRACT["version"], 42);
        for old in [
            "execute_code",
            "lookup_tools",
            "task_control",
            "use_coding_agent",
        ] {
            assert_eq!(Builtin::from_name(old), None);
        }
    }

    #[test]
    fn a_manager_command_reads_as_upstream_command_view() {
        let receipt = json!({"state":"confirmed","result":{"ok":true,"data":
            {"run_id":"r","request_id":"q","pending":true,"cursor":0,"next_cursor":3,"output":"a"}}});
        assert_eq!(
            model_payload("run_command", &receipt),
            json!({"id":"r","status":"running","next_cursor":"3","output":"a"})
        );
        let stopped = json!({"state":"failed","result":{"ok":false,"error":"timeout","data":
            {"run_id":"r","status":"failed","pending":false,"exit_code":-15,"next_cursor":3,"output":"a"}}});
        assert_eq!(
            model_payload("run_command", &stopped),
            json!({"ok":false,"error":"timeout","message":"命令已经结束：超过 timeout_seconds 设的时限，被停止",
                "id":"r","status":"failed","exit_code":-15,"next_cursor":"3","output":"a"})
        );
        let copied = json!({"state":"confirmed","result":{"ok":true,"data":{"size":1}}});
        assert_eq!(model_payload("copy_file", &copied), json!({"size":1}));
        // So does a plugin's own tool: its data, a list by name, and nothing said as nothing but ok.
        assert_eq!(model_payload("tea_lookup", &copied), json!({"size":1}));
        for (data, shown) in [
            (json!([1, 2]), json!({"result":[1,2]})),
            (json!({"a":null}), json!({"ok":true})),
            (Value::Null, json!({"ok":true})),
            (
                json!({"ok":false,"next_cursor":3}),
                json!({"ok":false,"next_cursor":"3"}),
            ),
        ] {
            let receipt = json!({"state":"confirmed","result":{"ok":true,"data":data}});
            assert_eq!(model_payload("tea_lookup", &receipt), shown);
        }
        let refused = json!({"state":"failed","result":{"ok":false,"error":"no_tea","data":{"left":0,"message":"没有茶了"}}});
        assert_eq!(
            model_payload("tea_lookup", &refused),
            json!({"ok":false,"error":"no_tea","message":"没有茶了","left":0})
        );
    }

    #[test]
    fn targets_carry_one_key_and_failures_one_shape() {
        assert_eq!(
            Target::parse(&json!({"space_id":"s"})).unwrap(),
            Some(Target::Space("s".into()))
        );
        assert_eq!(
            Target::parse(&json!({"self":true})).unwrap(),
            Some(Target::Myself)
        );
        assert!(Target::parse(&json!({"person_id":"p","space_id":"s"})).is_err());
        assert_eq!(
            model_payload(
                "copy_file",
                &json!({"state":"failed","result":{"error":"choose_one_source","message":"m","dispatched":false}})
            ),
            json!({"ok":false,"error":"choose_one_source","message":"m"})
        );
        assert_eq!(
            model_payload("send", &json!({"state":"unknown","result":null}))["status"],
            "unknown"
        );
        assert_eq!(
            model_payload(
                "send",
                &json!({"state":"confirmed","result":{"a":1,"b":null}})
            ),
            json!({"a":1})
        );
        assert_eq!(
            model_payload(
                "read_chat",
                &json!({"state":"confirmed","result":{"items":[],"next_cursor":42}})
            ),
            json!({"items":[],"next_cursor":"42"})
        );
        assert_eq!(
            model_payload(
                "read_result",
                &json!({"state":"confirmed","result":{"value":"a","next_offset":9}})
            ),
            json!({"value":"a","next_cursor":"9"})
        );
        assert_eq!(
            precheck("read_chat", &json!({"since":"2026-11-01T00:00:00"}))
                .unwrap()
                .error,
            "time_requires_timezone"
        );
        assert_eq!(
            precheck("read_command", &json!({"id":"r","cursor":"next"}))
                .unwrap()
                .error,
            "invalid_cursor"
        );
    }
}
