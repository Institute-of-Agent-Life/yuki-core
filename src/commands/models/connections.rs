//! Web search, and the connections beside the chat models.
use super::{Answer, Call, File, Plan, after, usage};
use crate::{Result, commands::said, model::profile_store::runtime::address};
use serde_json::{Map, Value, json};

const RETIRED: &str = "Tavily 在这里已停用，联网只用模型自带的搜索。没有修改。";
const SEARCH: [&str; 4] = ["bridge", "native", "both", "external"];

fn or_auto(value: &Value) -> &str {
    value.as_str().unwrap_or("auto")
}

pub(super) fn profile_search(
    file: &File,
    name: &str,
    values: &[&str],
    current: bool,
) -> Result<Plan> {
    let profile = file.profile(name)?;
    let (target, mode) = match values {
        [target] => (*target, if *target == "auto" { "auto" } else { "bridge" }),
        [target, mode] => (*target, *mode),
        _ => return Err(said("用法：<配置名|auto> [搜索模式]")),
    };
    if target != "auto" {
        file.profile(target)?;
    }
    if mode != "auto" && !SEARCH.contains(&mode) {
        return Err(said("搜索模式可选 auto、bridge、native、both、external。"));
    }
    let old = or_auto(&profile["search_connection"]);
    let old_mode = or_auto(&profile["search_mode"]);
    let stored = |value: &str| {
        if value == "auto" {
            Value::Null
        } else {
            json!(value)
        }
    };
    let edits = [
        file.set(&["profiles", name, "search_connection"], stored(target)),
        file.set(&["profiles", name, "search_mode"], stored(mode)),
    ];
    let command = if current {
        "route search".to_owned()
    } else {
        format!("search profile {name}")
    };
    Ok(Plan::new(
        format!("{name} 的联网搜索"),
        json!({"connection":old,"mode":old_mode}),
        json!({"connection":target,"mode":mode}),
        edits.into_iter().flatten().collect(),
    )
    .undo(format!("model {command} {old} {old_mode}")))
}

pub(super) async fn search(call: &Call<'_>, file: &File, words: &[&str]) -> Result<Answer> {
    let raw = file.raw();
    let plan = match words {
        [] | ["show"] => {
            let profiles: Map<String, Value> = raw["profiles"]
                .as_object()
                .into_iter()
                .flatten()
                .map(|(name, profile)| {
                    (
                        name.clone(),
                        json!({"mode":or_auto(&profile["search_mode"]),
                            "connection":or_auto(&profile["search_connection"])}),
                    )
                })
                .collect();
            return Answer::shown(&json!({"mode":or_auto(&raw["search"]["mode"]),
                "backend":or_auto(&raw["search_backend"]),"default":or_auto(&raw["search_connection"]),
                "profiles":profiles,"saved_pending_restart":file.view["apply_mode"] == "restart"}));
        }
        ["profile", name, values @ ..] => profile_search(file, name, values, false)?,
        [option @ ("mode" | "backend" | "default"), value] => {
            if matches!(
                (*option, *value),
                ("mode", "tavily" | "both") | ("backend", "tavily")
            ) {
                return Err(said(RETIRED));
            }
            let allowed = match *option {
                "mode" => matches!(*value, "auto" | "disabled" | "native"),
                "backend" => matches!(*value, "auto" | "model"),
                _ => {
                    *value == "auto" || {
                        file.profile(value)?;
                        true
                    }
                }
            };
            if !allowed {
                return Err(said(format!("search {option} 没有“{value}”这个选项。")));
            }
            let path: &[&str] = match *option {
                "mode" => &["search", "mode"],
                "backend" => &["search_backend"],
                _ => &["search_connection"],
            };
            let after = if *value == "auto" {
                Value::Null
            } else {
                json!(value)
            };
            let before = file.at(path);
            Plan::new(
                format!("全局搜索 {option}"),
                json!(or_auto(&before)),
                json!(value),
                file.set(path, after).into_iter().collect(),
            )
            .undo(format!("model search {option} {}", or_auto(&before)))
        }
        _ => {
            return Err(usage("search [show|mode|backend|default|profile] [参数…]"));
        }
    };
    plan.save(call, file).await
}

/// Pictures go to the main model and speech has its own variables, so these two connections only
/// lend their key to drawing. Changing them would not change what sees or hears.
fn independent(kind: &str) -> Result<()> {
    match kind {
        "embedding" => Ok(()),
        "vision" => Err(said(
            "vision 独立连接对看图不起作用：图片由主模型自己看。它只给新收藏的表情写说明，请在模型配置文件里改。没有修改。",
        )),
        "asr" => Err(said(
            "asr 独立连接在这里不起作用：语音识别由环境变量设置。没有修改。",
        )),
        _ => Err(said("类型为 vision、asr 或 embedding。")),
    }
}

pub(super) fn model(file: &File, kind: &str, values: &[&str]) -> Result<Plan> {
    independent(kind)?;
    let connection = &file.raw()[kind];
    if !connection.is_object() || connection["enabled"] == false {
        return Err(said(format!("没有启用的 {kind} 连接。")));
    }
    let [value] = values else {
        return Err(said("独立连接只接受一个模型名称。"));
    };
    let before = connection["model"].clone();
    let undo = format!("model route {kind} {}", before.as_str().unwrap_or_default());
    Ok(Plan::new(
        kind,
        before,
        json!(value),
        file.set(&[kind, "model"], json!(value))
            .into_iter()
            .collect(),
    )
    .undo(undo))
}

pub(super) async fn connection(call: &Call<'_>, file: &File, rest: &str) -> Result<Answer> {
    let raw = file.raw();
    let words: Vec<&str> = rest.split_whitespace().collect();
    if matches!(words.as_slice(), [] | ["show"]) {
        let mut shown = Map::new();
        for kind in ["embedding", "vision", "asr"] {
            let mut fields = Map::new();
            for name in [
                "enabled",
                "document_template_version",
                "model",
                "protocol",
                "provider",
                "dimensions",
                "query_instruct",
            ] {
                if let Some(value) = raw[kind].get(name) {
                    fields.insert(name.into(), value.clone());
                }
            }
            shown.insert(
                kind.into(),
                if raw[kind].is_object() {
                    fields.into()
                } else {
                    Value::Null
                },
            );
        }
        shown.insert(
            "saved_pending_restart".into(),
            json!(file.view["apply_mode"] == "restart"),
        );
        return Answer::shown(&shown.into());
    }
    let [verb, kind, args @ ..] = words.as_slice() else {
        return Err(usage(
            "connection [show|add|enable|disable|edit|delete] [类型] [参数…]",
        ));
    };
    let (verb, kind) = (*verb, *kind);
    independent(kind)?;
    let saved = &raw[kind];
    // The vector index opens at the start and only where the deployment asked for one.
    if call.store.vectors.is_none() && saved["enabled"] != false && verb != "delete" {
        return Err(said(
            "这个部署没有开启向量检索，向量连接在这里不起作用。没有修改。",
        ));
    }
    let undo = |line: String| format!("model connection {line}");
    let plan = match (verb, args) {
        ("add", [source, model]) => {
            if saved.is_object() {
                return Err(said(
                    "已有这条独立连接。要更换型号，请用 model connection edit。",
                ));
            }
            let from = file.profile(source)?;
            // The key goes along, so the address is the one that key is sent to now.
            let Some(url) = address(from)? else {
                return Err(said("独立连接需要写明地址的 API 配置。"));
            };
            // A chat endpoint takes the compatible path, not DashScope's native one.
            let made = json!({"base_url":url,
                "api_key_env":from["api_key_env"].as_str().unwrap_or_default(),
                "provider":"openai_compatible","model":model});
            Plan::new(
                kind,
                json!("未配置"),
                json!(model),
                file.set(&[kind], made).into_iter().collect(),
            )
            .undo(undo(format!("delete {kind}")))
        }
        _ if !saved.is_object() => {
            return Err(said(format!(
                "尚未配置 {kind}，请先用 model connection add 添加。"
            )));
        }
        ("edit", [field, _, ..]) => {
            let text = after(rest, 3);
            let to = match *field {
                "model" if args.len() == 2 => json!(text),
                "provider" if matches!(text, "qwen_dashscope" | "openai_compatible") => {
                    json!(text)
                }
                "dimensions" => text
                    .parse::<i64>()
                    .ok()
                    .filter(|n| *n > 0)
                    .map(|n| json!(n))
                    .ok_or_else(|| said("dimensions 的取值无效。"))?,
                "query_instruct" => json!(text),
                "model" | "provider" => {
                    return Err(said(format!("{field} 的取值无效。")));
                }
                _ => {
                    return Err(said(
                        "该连接不支持这个参数。用 model connection show 查看。",
                    ));
                }
            };
            let before = match (*field, &saved[*field]) {
                ("provider", Value::Null) => json!("qwen_dashscope"),
                ("dimensions", Value::Null) => json!(1024),
                (_, value) => value.clone(),
            };
            Plan::new(
                format!("{kind} {field}"),
                before.clone(),
                to.clone(),
                file.set(&[kind, field], to).into_iter().collect(),
            )
            .undo(undo(format!(
                "edit {kind} {field} {}",
                before.as_str().map_or(before.to_string(), str::to_owned)
            )))
        }
        ("delete", []) => Plan::new(
            kind,
            saved["model"].clone(),
            json!("已移除"),
            file.set(&[kind], Value::Null).into_iter().collect(),
        )
        .lasting("请用原连接重新添加"),
        ("enable" | "disable", []) => {
            let on = verb == "enable";
            let was = saved["enabled"] != false;
            let edit = file.set(&[kind, "enabled"], json!(on));
            Plan::new(
                kind,
                json!(was),
                json!(on),
                edit.into_iter().filter(|_| was != on).collect(),
            )
            .undo(undo(format!(
                "{} {kind}",
                if was { "enable" } else { "disable" }
            )))
        }
        _ => {
            return Err(usage(
                "connection [show|add|enable|disable|edit|delete] [类型] [参数…]",
            ));
        }
    };
    plan.save(call, file).await
}

/// The observer that decides when to join a conversation is not part of this Host.
pub(super) fn semantic(file: &File, words: &[&str]) -> Result<Answer> {
    if !matches!(words, [] | ["show"]) {
        return Err(said("语义接话连接在这里不起作用，不能修改。"));
    }
    let section = &file.raw()["semantic_observation"];
    let connections: Map<String, Value> = section["connections"]
        .as_object()
        .into_iter()
        .flatten()
        .map(|(name, item)| {
            (
                name.clone(),
                json!({"provider":item["provider"],"request_model":item["request_model"],
                    "response_model":item["response_model"],"timeout_seconds":item["timeout_seconds"]}),
            )
        })
        .collect();
    let route = section["route"].as_str().filter(|route| !route.is_empty());
    Answer::shown(&json!({
        "route":route.unwrap_or(if section.is_object() {"none"} else {"environment"}),
        "connections":connections,"matches_loaded":file.view["semantic_matches_loaded"]}))
}
