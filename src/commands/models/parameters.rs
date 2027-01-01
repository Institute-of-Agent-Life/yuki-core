//! One model configuration and its parameters.
use super::{CHAT, Call, File, IMAGE, Plan, answers, declares, model_of, usage};
use crate::{Result, commands::said};
use serde_json::{Map, Value, json};

enum Shape {
    Text,
    Choice(&'static [&'static str]),
    /// A whole number of at least this.
    Whole(i64),
    Number,
    Switch,
    Capabilities,
}
use Shape::{Capabilities, Choice, Number, Switch, Text, Whole};

struct Field {
    name: &'static str,
    shape: Shape,
    /// What holds when the file does not say.
    unset: fn() -> Value,
    optional: bool,
}

const PROTOCOLS: &[&str] = &[
    "chat_completions",
    "responses",
    "anthropic_messages",
    "gemini",
];
const ABILITIES: [&str; 6] = [
    "tools",
    "structured_output",
    "reasoning",
    "long_context",
    "native_web_search",
    "image_input",
];

const fn field(name: &'static str, shape: Shape, unset: fn() -> Value, optional: bool) -> Field {
    Field {
        name,
        shape,
        unset,
        optional,
    }
}
fn none() -> Value {
    Value::Null
}

static PROFILE: [Field; 18] = [
    field("model", Text, none, false),
    field(
        "protocol",
        Choice(PROTOCOLS),
        || json!("chat_completions"),
        true,
    ),
    field("capabilities", Capabilities, || json!([]), true),
    field(
        "structured_output_mode",
        Choice(&["function_tool", "json_schema", "text_json"]),
        || json!("function_tool"),
        true,
    ),
    field(
        "reasoning_effort",
        Choice(&["none", "minimal", "low", "medium", "high", "xhigh", "max"]),
        || json!("medium"),
        true,
    ),
    field("thinking_enabled", Switch, || json!(true), true),
    field("default_temperature", Number, none, false),
    field("default_max_output_tokens", Whole(1), none, false),
    field("max_output_tokens_limit", Whole(1), none, true),
    field("max_input_tokens", Whole(1), none, true),
    field("context_window_tokens", Whole(1), none, true),
    field("timeout_seconds", Number, none, false),
    field("connect_timeout_seconds", Number, || json!(10.0), true),
    field("max_retries", Whole(0), none, false),
    field("image_auto", Switch, || json!(true), true),
    field("image_edit_model", Text, none, true),
    field(
        "image_aspect",
        Choice(&["square", "portrait", "landscape"]),
        none,
        true,
    ),
    field("image_format", Choice(&["png", "jpeg", "webp"]), none, true),
];
/// What belongs to a protocol's own request; the vendor decides what holds unset.
static WIRE: [Field; 13] = [
    field("reasoning", Text, none, true),
    field(
        "token_field",
        Choice(&["max_tokens", "max_completion_tokens"]),
        none,
        true,
    ),
    field("send_temperature", Switch, none, true),
    field("send_tool_choice", Switch, none, true),
    field("replay_reasoning", Switch, none, true),
    field("reasoning_split", Switch, none, true),
    field("send_reasoning_effort", Switch, none, true),
    field("native_web_search", Switch, none, true),
    field("thinking_budget_tokens", Whole(1024), none, true),
    field("include_reasoning", Switch, none, true),
    field(
        "reasoning_format",
        Choice(&["parsed", "hidden"]),
        none,
        true,
    ),
    field(
        "tool_image_detail",
        Choice(&["low", "high", "auto", "original"]),
        none,
        true,
    ),
    field(
        GEMINI_RESOLUTION,
        Choice(&["low", "medium", "high", "ultra_high"]),
        none,
        true,
    ),
];
const GEMINI_RESOLUTION: &str = "tool_image_media_resolution";

pub(super) fn protocol(profile: &Value) -> &str {
    profile["protocol"].as_str().unwrap_or("chat_completions")
}

/// The wire options and ways of reasoning a protocol takes.
fn wire(protocol: &str) -> (Vec<&'static str>, &'static [&'static str]) {
    match protocol {
        "responses" => (vec!["tool_image_detail"], &[]),
        "anthropic_messages" => (
            vec!["reasoning", "thinking_budget_tokens"],
            &["effort", "budget"],
        ),
        "gemini" => (
            vec![
                "reasoning",
                "thinking_budget_tokens",
                "send_temperature",
                GEMINI_RESOLUTION,
            ],
            &["gemini", "budget"],
        ),
        _ => (
            WIRE.iter()
                .map(|field| field.name)
                .filter(|name| *name != GEMINI_RESOLUTION)
                .collect(),
            &[
                "effort",
                "thinking",
                "enable_thinking",
                "openrouter",
                "builtin",
            ],
        ),
    }
}

/// The value in force as it may be shown.
pub(super) fn value(profile: &Value, name: &str) -> Value {
    if name == "model" {
        return model_of(profile);
    }
    if name == "reasoning_effort" && profile.get("reasoning_effort_env").is_some() {
        return json!("env");
    }
    if name == "thinking_enabled"
        && let Some(mode) = profile.get("thinking_mode")
    {
        return mode.clone();
    }
    if let Some(field) = PROFILE.iter().find(|field| field.name == name) {
        return profile
            .get(name)
            .cloned()
            .unwrap_or_else(|| (field.unset)());
    }
    profile_options(profile)[name].clone()
}

fn profile_options(profile: &Value) -> Value {
    crate::model::profile_store::options(profile).unwrap_or(Value::Null)
}

/// Which control the adapter sends when thinking is on.
pub(super) fn control(profile: &Value) -> &'static str {
    let options = profile_options(profile);
    match (protocol(profile), options["reasoning"].as_str()) {
        ("responses", _) => "effort",
        (_, Some("budget" | "enable_thinking")) => "budget",
        (_, Some("builtin")) => "builtin",
        (_, Some("thinking")) if options["send_reasoning_effort"] != true => "switch",
        _ => "effort",
    }
}

fn choices(shape: &Shape) -> Value {
    match shape {
        Text => json!("string"),
        Choice(choices) => json!(choices),
        Whole(least) => json!({"type":"integer","minimum":least}),
        Number => json!("number"),
        Switch => json!("boolean"),
        Capabilities => json!(ABILITIES),
    }
}

pub(super) fn options(file: &File, name: &str) -> Result<Value> {
    let profile = file.profile(name)?;
    let (allowed, modes) = wire(protocol(profile));
    let mut edit = Map::new();
    let mut unset = Vec::new();
    for field in PROFILE
        .iter()
        .chain(WIRE.iter().filter(|field| allowed.contains(&field.name)))
    {
        let taken = if field.name == "reasoning" {
            json!(modes)
        } else {
            choices(&field.shape)
        };
        edit.insert(field.name.into(), taken);
        if field.optional {
            unset.push(field.name);
        }
    }
    Ok(json!({"profile":name,"edit":edit,"unset":unset}))
}

pub(super) fn inspect(file: &File, name: &str) -> Result<Value> {
    let profile = file.profile(name)?;
    let mut shown = json!({"profile":name,"provider":profile["provider"],"connection":"api",
        "search_mode":profile["search_mode"],"search_connection":profile["search_connection"],
        "thinking_control":control(profile)});
    for field in &PROFILE {
        shown[field.name] = value(profile, field.name);
    }
    let options = profile_options(profile);
    let (allowed, _) = wire(protocol(profile));
    shown["wire_options"] = allowed
        .iter()
        .map(|name| ((*name).to_owned(), options[*name].clone()))
        .collect::<Map<_, _>>()
        .into();
    Ok(shown)
}

/// A value typed for a parameter, or null when it does not read as one.
fn typed(shape: &Shape, text: &str) -> Value {
    match shape {
        Text => json!(text),
        Choice(choices) if choices.contains(&text) => json!(text),
        Whole(least) => match text.parse::<i64>() {
            Ok(number) if number >= *least => json!(number),
            _ => Value::Null,
        },
        Number => match text.parse::<f64>() {
            Ok(number) if number.is_finite() => json!(number),
            _ => Value::Null,
        },
        Switch => match text.to_ascii_lowercase().as_str() {
            "true" | "on" | "yes" | "1" => json!(true),
            "false" | "off" | "no" | "0" => json!(false),
            _ => Value::Null,
        },
        Capabilities if text == "none" => json!([]),
        Capabilities => {
            let given: Vec<&str> = text.split(',').collect();
            if given.iter().all(|name| ABILITIES.contains(name)) {
                json!(given)
            } else {
                Value::Null
            }
        }
        _ => Value::Null,
    }
}

/// What a submitted JSON value must be for the parameter of a new configuration.
pub(super) fn submitted(name: &str, value: &Value) -> Result<()> {
    let field = PROFILE
        .iter()
        .find(|field| field.name == name)
        .ok_or_else(|| said("请用 model options 查看可配置参数。"))?;
    let fits = match (&field.shape, value) {
        (Text, Value::String(text)) => !text.is_empty(),
        (Choice(choices), Value::String(text)) => choices.contains(&text.as_str()),
        (Whole(least), value) => value.as_i64().is_some_and(|n| n >= *least),
        (Number, value) => value.is_number(),
        (Switch, value) => value.is_boolean(),
        (Capabilities, Value::Array(all)) => all
            .iter()
            .all(|one| one.as_str().is_some_and(|one| ABILITIES.contains(&one))),
        _ => false,
    };
    if fits {
        Ok(())
    } else {
        Err(said(format!("{name} 的取值无效。")))
    }
}

fn set(file: &File, name: &str, field: &str, after: Value) -> Result<Plan> {
    let profile = file.profile(name)?;
    let mut edits = Vec::new();
    if WIRE.iter().any(|known| known.name == field) {
        let protocol = protocol(profile);
        let (allowed, modes) = wire(protocol);
        if field == GEMINI_RESOLUTION && protocol == "chat_completions" && !after.is_null() {
            return Err(said(
                "该分辨率提示只用于 Gemini。聊天兼容协议使用 tool_image_detail。",
            ));
        }
        if !allowed.contains(&field)
            || field == "reasoning" && after.as_str().is_some_and(|mode| !modes.contains(&mode))
        {
            return Err(said("当前协议不支持这个选项。用 model options 查看。"));
        }
        if field == "thinking_budget_tokens" && !after.is_null() && control(profile) != "budget" {
            return Err(said(
                "当前连接不使用思考预算。用 model options 查看可用的思考方式。",
            ));
        }
        // An empty table would say that the vendor's own options are set.
        let mut options = profile["wire_options"].clone();
        if !options.is_object() {
            options = json!({});
        }
        if let Some(fields) = options.as_object_mut() {
            if after.is_null() {
                fields.remove(field);
            } else {
                fields.insert(field.into(), after);
            }
        }
        if options == json!({}) {
            options = Value::Null;
        }
        edits.extend(file.set(&["profiles", name, "wire_options"], options));
    } else {
        edits.extend(file.set(&["profiles", name, field], after));
        let other = match field {
            "model" => "model_env",
            "thinking_enabled" => "thinking_mode",
            "reasoning_effort" => "reasoning_effort_env",
            _ => "",
        };
        if !other.is_empty() {
            edits.extend(file.set(&["profiles", name, other], Value::Null));
        }
    }
    let mut next = profile.clone();
    for edit in &edits {
        if let (Some(field), Some(fields)) = (edit["path"][2].as_str(), next.as_object_mut()) {
            if edit["after"].is_null() {
                fields.remove(field);
            } else {
                fields.insert(field.into(), edit["after"].clone());
            }
        }
    }
    let mut plan = Plan::new(
        format!("{name} {field}"),
        value(profile, field),
        value(&next, field),
        edits,
    );
    let thinks = matches!(value(&next, "thinking_enabled"), Value::Bool(true))
        || value(&next, "thinking_enabled") == "enabled";
    match field {
        "reasoning_effort" | "thinking_budget_tokens" if !thinks => {
            plan.note.push("已保存，思考请求未开启。".into());
        }
        "reasoning_effort" if control(&next) == "effort" => {
            plan.note.push("实际支持的档位以服务商为准。".into());
        }
        "reasoning_effort" => plan
            .note
            .push("已保存档位，当前连接不发送档位参数。".into()),
        "default_temperature" if profile_options(&next)["send_temperature"] != true => {
            plan.note.push("当前协议设置不发送温度参数。".into());
        }
        _ => {}
    }
    Ok(plan)
}

fn parameter(file: &File, action: &str, words: &[&str]) -> Result<Plan> {
    let (name, field, text) = match (action, words) {
        ("unset", [name, field]) => (*name, *field, None),
        ("edit", [name, field, value]) => (*name, *field, Some(*value)),
        ("effort", [value]) => (file.main(), "reasoning_effort", Some(*value)),
        ("effort", [name, value]) => (*name, "reasoning_effort", Some(*value)),
        ("thinking", [value @ ("on" | "off")]) => (file.main(), "thinking_enabled", Some(*value)),
        ("thinking", [name, value @ ("on" | "off")]) => (*name, "thinking_enabled", Some(*value)),
        ("unset", _) => return Err(usage("unset <模型配置名> <参数>")),
        ("effort", _) => return Err(usage("effort [模型配置名] <档位>")),
        ("thinking", _) => return Err(usage("thinking [模型配置名] on|off")),
        _ => return Err(usage("edit <模型配置名> <参数> <值>")),
    };
    file.profile(name)?;
    let known = PROFILE
        .iter()
        .chain(&WIRE)
        .find(|known| known.name == field)
        .ok_or_else(|| said("只能改 model options 列出的模型参数。"))?;
    let after = match text {
        None if known.optional => Value::Null,
        None => {
            return Err(said("只能清除可选参数。用 model options 查看可恢复项。"));
        }
        Some(text) => {
            let value = typed(&known.shape, text);
            if value.is_null() {
                return Err(said(format!("{field} 的取值无效。")));
            }
            value
        }
    };
    set(file, name, field, after)
}

pub(super) fn fresh(file: &File, name: &str) -> Result<()> {
    let fits = !name.is_empty()
        && name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c));
    if !fits {
        return Err(said("配置名只能用英文字母、数字、下划线、点和连字符。"));
    }
    if file.raw()["profiles"].get(name).is_some() {
        return Err(said(format!(
            "已有同名配置 {name}，请另取名或用 model edit。"
        )));
    }
    Ok(())
}

fn add(file: &File, name: &str, source: &str, model: &str, image: bool) -> Result<Plan> {
    fresh(file, name)?;
    let mut profile = file.profile(source)?.clone();
    if image {
        super::draws(&profile)?;
    }
    let fields = profile.as_object_mut().ok_or("validation_error")?;
    fields.insert("model".into(), json!(model));
    fields.remove("model_env");
    if image {
        fields.insert("timeout_seconds".into(), json!(600.0));
        fields.insert("capabilities".into(), json!([]));
        fields.remove("search_mode");
        fields.remove("search_connection");
    } else if fields.get("search_connection").is_some_and(|c| c == source) {
        fields.insert("search_connection".into(), json!(name));
    }
    let edit = json!({"path":["profiles",name],"before":null,"after":profile,"headers_of":source});
    Ok(Plan::new(
        format!("模型配置 {name}"),
        Value::Null,
        json!(model),
        vec![edit],
    ))
}

/// Every route, spare and search that would outlive the profile stands against removing it.
pub(super) fn deletable(file: &File, name: &str) -> Result<()> {
    file.profile(name)?;
    let raw = file.raw();
    let mut uses = Vec::new();
    for (task, head) in raw["routes"].as_object().into_iter().flatten() {
        if head == name {
            uses.push(task.clone());
        }
    }
    for (task, _) in raw["fallbacks"].as_object().into_iter().flatten() {
        if file.spares(task).contains(&name) {
            uses.push(format!("{task} 备用"));
        }
    }
    if raw["search_connection"] == name {
        uses.push("全局搜索".into());
    }
    for (other, profile) in raw["profiles"].as_object().into_iter().flatten() {
        if other != name && profile["search_connection"] == name {
            uses.push(format!("{other} 的搜索"));
        }
    }
    if uses.is_empty() {
        return Ok(());
    }
    Err(said(format!(
        "{name} 仍用于{}，请先更换这些连接。",
        uses.join("、")
    )))
}

fn presets() -> Vec<Value> {
    crate::model::profile_store::presets().unwrap_or_default()
}

pub(super) fn providers() -> Value {
    let mut choices: std::collections::BTreeMap<String, std::collections::BTreeSet<String>> =
        Default::default();
    for preset in presets() {
        if let (Some(provider), Some(protocol), Some(_)) = (
            preset["provider"].as_str(),
            preset["protocol"].as_str(),
            preset["default_base_url"]
                .as_str()
                .filter(|url| !url.is_empty()),
        ) {
            choices
                .entry(provider.into())
                .or_default()
                .insert(protocol.into());
        }
    }
    json!(choices)
}

pub(super) fn address(url: &str) -> Result<()> {
    let plain = reqwest::Url::parse(url).is_ok_and(|url| {
        matches!(url.scheme(), "http" | "https")
            && url.has_host()
            && url.username().is_empty()
            && url.password().is_none()
            && url.query().is_none()
            && url.fragment().is_none()
    });
    if plain {
        Ok(())
    } else {
        Err(said("请使用不含认证信息、查询参数或片段的 HTTP(S) 地址。"))
    }
}

/// A new connection: a preset with the variable its key is usually in, or an address without one.
/// A custom host never inherits a preset's credential.
pub(super) fn connection(
    vendor: &str,
    model: &str,
    protocol: Option<&str>,
    url: Option<&str>,
) -> Result<Value> {
    if protocol.is_some_and(|protocol| !PROTOCOLS.contains(&protocol)) {
        return Err(said(format!("协议可选 {}。", PROTOCOLS.join("、"))));
    }
    let (vendor, protocol, url, alias) = if let Some(url) = url {
        address(url)?;
        let vendor = if vendor == "custom" {
            "openai_compatible"
        } else {
            vendor
        };
        if matches!(
            vendor.to_ascii_lowercase().as_str(),
            "fake" | "subscription"
        ) {
            return Err(said("请写供应商名，自填地址写 custom。"));
        }
        (vendor, json!(protocol), json!(url), json!(""))
    } else {
        let preset = presets()
            .into_iter()
            .find(|preset| {
                preset["provider"] == vendor
                    && preset["default_base_url"]
                        .as_str()
                        .is_some_and(|url| !url.is_empty())
                    && protocol.is_none_or(|protocol| preset["protocol"] == protocol)
            })
            .ok_or_else(|| said("用 model provider 查看预设，或填写协议和地址。"))?;
        (
            vendor,
            preset["protocol"].clone(),
            preset["default_base_url"].clone(),
            preset["api_key_env_suggestion"].clone(),
        )
    };
    let mut made = json!({"provider":vendor,"protocol":protocol,"model":model,"base_url":url,"api_key_env":alias,
        "timeout_seconds":600.0,"max_retries":2,"default_temperature":0.7,"default_max_output_tokens":8192,
        "capabilities":[],"image_auto":false,"structured_output_mode":"text_json"});
    // TOML has no null: what the file will not hold is not part of the change.
    if let Some(fields) = made.as_object_mut() {
        fields.retain(|_, value| !value.is_null());
    }
    Ok(made)
}

pub(super) fn plan(file: &File, action: &str, words: &[&str]) -> Result<Plan> {
    match (action, words) {
        ("add", [name, source, model]) => add(file, name, source, model, false),
        ("add", [name, source, model, image]) if *image == IMAGE => {
            add(file, name, source, model, true)
        }
        ("add", _) => Err(usage(
            "add <新配置名> <已有配置名> <模型ID> [image_generation]",
        )),
        ("delete", [name, reviewed]) => {
            let revision = file.view["revision"].to_string();
            if *reviewed != revision {
                return Err("version_conflict".into());
            }
            deletable(file, name)?;
            let edits = file.set(&["profiles", *name], Value::Null);
            Ok(Plan::new(
                format!("模型配置 {name}"),
                model_of(file.profile(name)?),
                json!("已删除"),
                edits.into_iter().collect(),
            )
            .lasting("不可撤回"))
        }
        ("delete", _) => Err(usage("delete <模型配置名>")),
        ("provider", [name, vendor, model, rest @ ..]) if rest.len() <= 2 => {
            fresh(file, name)?;
            let profile = connection(vendor, model, rest.first().copied(), rest.get(1).copied())?;
            let edit = json!({"path":["profiles",name],"before":null,"after":profile});
            Ok(Plan::new(
                format!("模型配置 {name}"),
                Value::Null,
                json!(model),
                vec![edit],
            ))
        }
        ("provider", _) => Err(usage("provider [新配置名 供应商 模型ID [协议 [地址]]]")),
        _ => parameter(file, action, words),
    }
}

/// A profile that answers now is tried before its model or protocol changes under it.
pub(super) async fn check(call: &Call<'_>, file: &File, plan: &Plan) -> Result<()> {
    let live = file.chain(CHAT);
    for edit in &plan.edits {
        let (Some(name), Some(field)) = (edit["path"][1].as_str(), edit["path"][2].as_str()) else {
            continue;
        };
        if live.contains(&name) && matches!(field, "model" | "protocol") {
            let value = if edit["after"].is_null() {
                json!("chat_completions")
            } else {
                edit["after"].clone()
            };
            return answers(call, file, name, json!({(field):value})).await;
        }
    }
    keeps_tools(file, plan)
}

/// A profile that answers chats keeps the tools every chat offers.
pub(super) fn keeps_tools(file: &File, plan: &Plan) -> Result<()> {
    let live = file.chain(CHAT);
    for edit in &plan.edits {
        let (Some(name), Some("capabilities")) =
            (edit["path"][1].as_str(), edit["path"][2].as_str())
        else {
            continue;
        };
        if live.contains(&name) && !declares(&json!({"capabilities":edit["after"]}), "tools") {
            return Err(said(format!(
                "{name} 正在用于聊天，不能去掉 tools。没有修改。"
            )));
        }
    }
    Ok(())
}
