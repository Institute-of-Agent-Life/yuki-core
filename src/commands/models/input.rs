//! Model connections an administrator describes in their own private messages. The command names
//! where in those messages an address and a key stand; a key itself is never an argument.
use super::{Answer, CHAT, Call, File, IMAGE, Plan, credentials, model_of, own_words, parameters};
use crate::{
    Result,
    commands::said,
    model::profile_store::{runtime::address, task_supported},
};
use serde::Deserialize;
use serde_json::{Map, Value, json};
use std::collections::BTreeMap;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Quote {
    event: Option<i64>,
    line: Option<usize>,
    #[serde(default)]
    after: String,
    #[serde(default)]
    before: String,
}
impl Quote {
    fn read(&self, text: &str) -> Result<String> {
        let mut text = text;
        if let Some(line) = self.line {
            text = line
                .checked_sub(1)
                .and_then(|n| text.lines().nth(n))
                .ok_or_else(|| said("本人原文没有这一行。"))?;
        }
        if !self.after.is_empty() {
            if text.matches(&self.after).count() != 1 {
                return Err(said("请指定原文中唯一的起始分隔。"));
            }
            text = text.split_once(&self.after).map_or("", |(_, rest)| rest);
        }
        if !self.before.is_empty() {
            text = text
                .split_once(&self.before)
                .map(|(start, _)| start)
                .ok_or_else(|| said("找不到结束分隔。"))?;
        }
        let value = text.trim();
        if value.is_empty() || !value.bytes().all(|b| (0x20..0x7f).contains(&b)) {
            return Err(said("请选取能作为请求头发送的一段本人原文。"));
        }
        Ok(value.to_owned())
    }
}

type Items = BTreeMap<String, Map<String, Value>>;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Asked {
    #[serde(default)]
    profiles: Items,
    #[serde(default)]
    connections: Items,
    #[serde(default)]
    semantic: Items,
    #[serde(default)]
    routes: BTreeMap<String, String>,
    #[serde(default)]
    fallbacks: BTreeMap<String, Vec<String>>,
    revision: Option<u64>,
}

/// Whether the message names this address or name by itself, not as a part of another one or
/// inside a redirect.
fn names(text: &str, value: &str) -> bool {
    let (text, value) = if value.contains("://") {
        (text.to_owned(), value.to_owned())
    } else {
        (text.to_lowercase(), value.to_lowercase())
    };
    let alone = |c: char| !c.is_ascii() || c.is_ascii_whitespace() || "\"'<>[]()=".contains(c);
    !value.is_empty()
        && text.match_indices(&value).any(|(start, _)| {
            let (before, after) = (&text[..start], &text[start + value.len()..]);
            let redirect = value.contains("://")
                && before.ends_with('=')
                && before
                    .split_whitespace()
                    .last()
                    .is_some_and(|word| word.contains("://"));
            !redirect
                && before.chars().last().is_none_or(alone)
                && after.chars().next().is_none_or(alone)
        })
}

/// The protocol an address names by its request path, and the address without that path.
fn endpoint(url: &str, model: &str, protocol: &str) -> Result<String> {
    parameters::address(url)?;
    let root = url.trim_end_matches('/');
    let gemini = format!(
        "/models/{}:generateContent",
        model.trim_start_matches("models/")
    );
    for (named, path) in [
        ("chat_completions", "/chat/completions"),
        ("responses", "/responses"),
        ("anthropic_messages", "/messages"),
        ("gemini", gemini.as_str()),
    ] {
        if let Some(root) = root.strip_suffix(path) {
            return if named == protocol {
                Ok(root.to_owned())
            } else {
                Err(said("协议与完整地址不一致。"))
            };
        }
    }
    Ok(root.to_owned())
}

fn take(fields: &mut Map<String, Value>, name: &str) -> Result<Option<String>> {
    match fields.remove(name) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(text)) if !text.is_empty() => Ok(Some(text)),
        Some(_) => Err(said("请核对地址、协议、型号、参数和原文引用。")),
    }
}

/// A new configuration, for the receiver the administrator named themselves.
fn profile(mut fields: Map<String, Value>, text: &str) -> Result<Value> {
    let url = take(&mut fields, "base_url")?;
    let preset = take(&mut fields, "preset")?;
    let vendor = take(&mut fields, "provider")?;
    let (Some(model), Some(protocol)) =
        (take(&mut fields, "model")?, take(&mut fields, "protocol")?)
    else {
        return Err(said("新增模型要写明 model 和 protocol。"));
    };
    let mut made = match (&url, &preset) {
        (Some(url), None) => {
            if !names(text, url) {
                return Err(said("请引用本人指定的完整接收地址。"));
            }
            let root = endpoint(url, &model, &protocol)?;
            let vendor = vendor.as_deref().unwrap_or("custom");
            parameters::connection(vendor, &model, Some(&protocol), Some(&root))?
        }
        (None, Some(preset)) => {
            let spoken = crate::model::profile_store::presets()?.iter().any(|known| {
                let title = known["display_name"].as_str().unwrap_or_default();
                let title = title.split(" · ").next().unwrap_or_default();
                known["provider"] == json!(preset)
                    && known["protocol"] == json!(protocol)
                    && std::iter::once(preset.as_str())
                        .chain(title.split(" / "))
                        .any(|name| names(text, name))
            });
            if !spoken {
                return Err(said("请使用本人明确选择的预设或地址。"));
            }
            parameters::connection(preset, &model, Some(&protocol), None)?
        }
        _ => return Err(said("请引用本人指定的完整接收地址，或写一个预设。")),
    };
    for (name, value) in fields {
        parameters::submitted(&name, &value)?;
        made[&name] = value;
    }
    Ok(made)
}

/// The name a key is kept under. A name shared with another configuration is left to it.
fn slot(file: &File, kind: &str, name: &str, request: &str, current: &str) -> String {
    let shared = credentials(file.raw())
        .iter()
        .filter(|(_, _, field, item)| item[*field] == current)
        .count();
    if current.starts_with("YUKI_PRIVATE_") && shared <= 1 {
        return current.to_owned();
    }
    // The same request asks for the same name again after a restart.
    let hash = crate::memory::scope::hash(&json!(["model-key", request, kind, name]));
    format!("YUKI_PRIVATE_{}", hash[..32].to_uppercase())
}

pub(super) async fn apply(call: &Call<'_>, file: &File, rest: &str) -> Result<Answer> {
    let asked: Asked = serde_json::from_str(rest)
        .map_err(|_| said("请按 help model apply 提供 JSON。密钥仅传事件和片段引用。"))?;
    if asked
        .revision
        .is_some_and(|revision| file.view["revision"] != json!(revision))
    {
        return Err(said("目录已变更，请重新查看 model inventory。"));
    }
    if !asked.semantic.is_empty() {
        return Err(said("语义接话连接在这里不起作用，不能修改。"));
    }
    if !asked.connections.is_empty() {
        return Err(said(
            "独立连接请用 model connection 修改；看图和语音识别的独立连接在这里不起作用。",
        ));
    }
    let own = own_words(call).await?;
    let words = |event: Option<i64>| -> Result<&str> {
        let event = event.unwrap_or(call.who.event);
        own.iter()
            .find(|(id, _)| *id == event)
            .map(|(_, text)| text.as_str())
            .ok_or_else(|| said("只能引用本次工作已收到且仍有效的本人私聊原文。"))
    };
    let request = call.who.request();
    let mut edits = Vec::new();
    let mut keys = Map::new();
    let (mut from, mut to) = (Map::new(), Map::new());
    let mut created = Vec::new();
    for (name, mut fields) in asked.profiles {
        let key: Option<Quote> = fields
            .remove("key")
            .map(serde_json::from_value)
            .transpose()
            .map_err(|_| said("key 只写 event、line、after 和 before。"))?;
        let text = words(match fields.remove("destination_event") {
            None => None,
            Some(event) => Some(event.as_i64().ok_or("validation_error")?),
        })?;
        let saved = &file.raw()["profiles"][name.as_str()];
        let key = key
            .map(|quote| -> Result<String> { quote.read(words(quote.event)?) })
            .transpose()?;
        let label = format!("model.{name}");
        if saved.is_null() {
            parameters::fresh(file, &name)?;
            let mut made = profile(fields, text)?;
            if let Some(key) = key {
                let alias = slot(file, "model", &name, &request, "");
                made["api_key_env"] = json!(alias);
                keys.insert(alias, json!(key));
            }
            from.insert(label.clone(), Value::Null);
            to.insert(
                label,
                json!({"provider":made["provider"],"model":made["model"],"protocol":made["protocol"]}),
            );
            edits.push(json!({"path":["profiles",name],"before":null,"after":made}));
            created.push(name);
            continue;
        }
        let Some(key) = key.filter(|_| fields.is_empty()) else {
            return Err(said("已有模型只在这里换密钥，修改参数请用对应编辑命令。"));
        };
        let known = address(saved)?.unwrap_or_default();
        if !names(text, &name) && !names(text, &known) {
            return Err(said("请本人明确接收密钥的配置名、地址或预设。"));
        }
        let current = saved["api_key_env"].as_str().unwrap_or_default();
        let alias = slot(file, "model", &name, &request, current);
        edits.extend(file.set(&["profiles", &name, "api_key_env"], json!(alias)));
        keys.insert(alias, json!(key));
        let view = json!({"provider":saved["provider"],"model":model_of(saved),"protocol":parameters::protocol(saved)});
        from.insert(label.clone(), view.clone());
        to.insert(label, view);
    }
    let mut tasks: Vec<&String> = asked.routes.keys().chain(asked.fallbacks.keys()).collect();
    tasks.sort_unstable();
    tasks.dedup();
    for task in tasks {
        if task == CHAT {
            return Err(said(
                "主聊天和聊天备用请用 model use 或 model fallback 试连切换。",
            ));
        }
        if task != IMAGE && !task_supported(task) {
            return Err(said("没有这个用途，见 model show。"));
        }
        let head = asked.routes.get(task).map(String::as_str);
        let head = head.or(file.head(task));
        let spares: Vec<&str> = match asked.fallbacks.get(task) {
            Some(spares) => spares.iter().map(String::as_str).collect(),
            None => file.spares(task),
        };
        for name in head.iter().chain(&spares) {
            if !created.iter().any(|made| made == name) {
                file.profile(name)?;
            }
        }
        let now: Vec<&str> = head.into_iter().chain(spares.iter().copied()).collect();
        from.insert(task.clone(), json!(file.chain(task)));
        to.insert(task.clone(), json!(now));
        edits.extend(file.route(task, head, &spares));
    }
    let mut plan = Plan::new("模型配置", from.into(), to.into(), edits)
        .lasting("按原用途和顺序恢复，密钥需本人重新提供。");
    plan.note
        .push(format!("已更新 {} 个密钥，没有试连。", keys.len()));
    plan.keys = keys;
    plan.save(call, file).await
}

pub(super) async fn inventory(call: &Call<'_>, file: &File) -> Result<Answer> {
    let own = own_words(call).await?;
    let raw = file.raw();
    let mut saved = Map::new();
    let mut aliases: BTreeMap<&str, Vec<String>> = BTreeMap::new();
    for (kind, name, field, item) in credentials(raw) {
        let label = format!("{kind}.{name}");
        if let Some(alias) = item[field].as_str().filter(|alias| !alias.is_empty()) {
            aliases.entry(alias).or_default().push(label.clone());
        }
        let mut shown = Map::new();
        for field in [
            "enabled",
            "provider",
            "protocol",
            "model",
            "capabilities",
            "structured_output_mode",
            "image_auto",
            "search_connection",
        ] {
            if let Some(value) = item.get(field) {
                shown.insert(field.into(), value.clone());
            }
        }
        // A file written elsewhere may carry a credential in its address.
        if let Ok(Some(url)) = address(item)
            && parameters::address(&url).is_ok()
        {
            shown.insert("base_url".into(), json!(url));
        }
        saved.insert(label, shown.into());
    }
    let shared: Vec<_> = aliases.into_values().filter(|u| u.len() > 1).collect();
    let inputs: Vec<Value> = own
        .iter()
        .map(|(event, text)| json!({"event":event,"lines":text.lines().count()}))
        .collect();
    let main = &raw["profiles"][file.main()];
    Answer::shown(
        &json!({"revision":file.view["revision"],"saved":saved,"routes":raw["routes"],
        "running":{"routes":crate::model::profile_store::running(call.store).await?},
        "missing_capabilities":crate::model::profile_store::lacking(raw),
        "fallbacks":raw["fallbacks"],"shared_keys":shared,"matches_loaded":file.view["matches_loaded"],
        "main_image_input":super::declares(main, "image_input"),
        "pending_restart":file.view["apply_mode"] == "restart","trigger":call.who.event,"inputs":inputs}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_address_counts_only_when_it_stands_by_itself() {
        let url = "https://example.org/v1";
        assert!(names("用 https://example.org/v1 新增", url));
        assert!(!names("用 https://example.org/v1beta 新增", url));
        assert!(!names("https://other.org/?to=https://example.org/v1", url));
        assert!(names("请用 DeepSeek，谢谢", "deepseek"));
        assert!(!names("deepseeker", "deepseek"));
    }

    #[test]
    fn a_quote_selects_one_part_of_the_message() {
        let quote = |value: Value| serde_json::from_value::<Quote>(value).unwrap();
        let text = "https://example.org/v1\n密钥：abc-123（新）";
        let key = quote(json!({"line":2,"after":"：","before":"（"}));
        assert_eq!(key.read(text).unwrap(), "abc-123");
        assert!(quote(json!({"line":3})).read(text).is_err());
        assert!(quote(json!({"line":2})).read(text).is_err());
    }

    #[test]
    fn a_full_address_agrees_with_its_protocol() {
        let whole = "https://example.org/api/v3/responses";
        let root = "https://example.org/api/v3";
        assert_eq!(endpoint(whole, "m", "responses").unwrap(), root);
        assert!(endpoint(whole, "m", "gemini").is_err());
        assert_eq!(endpoint(root, "m", "responses").unwrap(), root);
    }
}
