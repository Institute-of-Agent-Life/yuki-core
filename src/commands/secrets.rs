//! `/ai secret`: write-only credential input, and the two commands that show and delete names.
//!
//! A typed value is taken out of the message before admission, so no event, prompt, log or answer ever
//! holds it. It waits in this process's memory for the worker that runs the command; a stop loses it, and
//! the sender is asked to send it again.
use super::{Caller, Change, catalog::word, said, unavailable};
use crate::{
    Result,
    ingress::admit::{Frame, Kind, Segment},
    operator::{
        config::Authority,
        domain::{self, Request},
    },
    privacy::secrets,
    store::{Mutation, Store},
};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::{
    collections::HashMap,
    sync::{LazyLock, Mutex, MutexGuard, PoisonError},
    time::{Duration, Instant},
};
use unicode_normalization::UnicodeNormalization;

const HIDDEN: &str = "/ai secret [内容已隐藏]";
const REMINDER: &str = "请撤回平台上的原消息。";
const KEPT: Duration = Duration::from_secs(600);
const MOST: usize = 64;

type Key = (String, String);
/// A received value until its command ran, by the receiving Bot and the message's own key.
#[derive(Default)]
struct Waiting {
    held: HashMap<Key, (Instant, String)>,
    /// Those of the admission that has not committed.
    fresh: Vec<Key>,
}
impl Waiting {
    fn hold(&mut self, key: Key, given: &str) {
        self.held
            .insert(key.clone(), (Instant::now(), given.to_owned()));
        self.fresh.push(key);
    }
    /// A committed admission keeps its place and the oldest value gives way; any other leaves nothing.
    fn admitted(&mut self, committed: bool) {
        for key in std::mem::take(&mut self.fresh) {
            if !committed {
                self.held.remove(&key);
            }
        }
        while self.held.len() > MOST
            && let Some(oldest) = self
                .held
                .iter()
                .min_by_key(|(_, (at, _))| *at)
                .map(|(key, _)| key.clone())
        {
            self.held.remove(&oldest);
        }
    }
}
static WAITING: LazyLock<Mutex<Waiting>> = LazyLock::new(Default::default);
fn waiting() -> MutexGuard<'static, Waiting> {
    let mut waiting = WAITING.lock().unwrap_or_else(PoisonError::into_inner);
    waiting.held.retain(|_, (at, _)| at.elapsed() < KEPT);
    waiting
}

/// Whatever parts words, or stands beside them and shows nothing.
fn blank(c: char) -> bool {
    c.is_whitespace()
        || c.is_control()
        || matches!(c, '\u{ad}' | '\u{180e}' | '\u{200b}'..='\u{200f}' | '\u{202a}'..='\u{202e}'
            | '\u{2060}'..='\u{206f}' | '\u{fe00}'..='\u{fe0f}' | '\u{feff}')
}
/// The first word as it reads, whatever its letter case and width, and what follows it.
fn read(text: &str) -> (String, &str) {
    let text = text.trim_matches(blank);
    let (first, rest) = text.split_at(text.find(blank).unwrap_or(text.len()));
    let first: String = first.nfkc().collect();
    (first.to_lowercase(), rest.trim_matches(blank))
}
/// The words after the mentions a message starts with, however the platform wrote them.
fn addressed(mut text: &str) -> &str {
    loop {
        text = text.trim_start_matches(blank);
        let next = if text.starts_with("[提及") || text.starts_with("[CQ:") {
            text.split_once(']').map(|(_, rest)| rest)
        } else if text.starts_with(['@', '＠']) {
            text.find(blank).map(|at| &text[at..])
        } else {
            None
        };
        match next {
            Some(next) => text = next,
            None => return text,
        }
    }
}

/// What follows `/ai secret` where that may hold a value. Listing, deleting a name and cancelling hold none.
/// It reads more than the command does: a line that only looks like the command would keep the value too.
fn input(text: &str) -> Option<&str> {
    let (ai, rest) = read(addressed(text));
    let (first, rest) = read(rest);
    let (family, given, typed) = if first == "admin" {
        let (family, given) = read(rest);
        (family, given, false)
    } else {
        (first, rest, true)
    };
    if !(ai == "/ai" || ai.starts_with("/ai@")) || family != "secret" {
        return None;
    }
    let (action, name) = read(given);
    let harmless = match action.as_str() {
        "" | "list" | "cancel" => name.is_empty(),
        "delete" => name.is_empty() || secrets::valid_name(name),
        _ => false,
    };
    // The administrator's family has no way to save one, so what was typed there is hidden and dropped.
    (!harmless).then_some(if typed { given } else { "" })
}

/// Take the value out of a message before anything stores the message. What the platform quotes from such a
/// message is hidden too. Returns a value its sender may save; an edit, or an echo of one, has none.
pub(crate) fn mask(frame: &mut Frame) -> Option<String> {
    for segment in &mut frame.segments {
        if let Segment::Reply {
            snapshot: Some(quoted),
            ..
        } = segment
            && (input(&quoted.text).is_some() || input(&quoted.segments.concat()).is_some())
        {
            quoted.text = HIDDEN.into();
            quoted.segments.clear();
            quoted.attachments.clear();
        }
    }
    // A leading mention stands before the words in the rendered text, and is no part of them.
    let words: String = frame
        .segments
        .iter()
        .filter_map(|segment| match segment {
            Segment::Text { text } => Some(text.as_str()),
            _ => None,
        })
        .collect();
    // The rendered text also names the attachments, which are no part of a value.
    let given = input(&words)
        .or_else(|| frame.text.as_deref().and_then(input))?
        .to_owned();
    frame.segments = vec![Segment::Text {
        text: HIDDEN.into(),
    }];
    if frame.text.is_some() {
        frame.text = Some(HIDDEN.into());
    }
    (frame.kind == Kind::Message && !given.is_empty() && frame.space.is_none()).then_some(given)
}

/// Keep the value of a message being admitted until its command runs. A message seen before has no place
/// here: its event is never claimed again. The writer says next whether the admission committed.
pub(crate) fn hold(stage: &str, source: &str, given: &str) {
    waiting().hold((stage.to_owned(), source.to_owned()), given);
}
pub(crate) fn admitted(committed: bool) {
    let mut waiting = waiting();
    if !waiting.fresh.is_empty() {
        waiting.admitted(committed);
    }
}

/// Hide what a message fetched from the platform typed, wherever its answer repeats the words.
pub(crate) fn scrub(value: &mut Value) {
    match value {
        Value::String(text) if input(text).is_some() => *text = HIDDEN.into(),
        Value::Array(items) => {
            let words: String = items
                .iter()
                .filter_map(|item| item["data"]["text"].as_str())
                .collect();
            if input(&words).is_some() {
                *items = vec![json!({"type":"text","data":{"text":HIDDEN}})];
            } else {
                items.iter_mut().for_each(scrub);
            }
        }
        Value::Object(fields) => fields.values_mut().for_each(scrub),
        _ => {}
    }
}

/// The text a message is compared by when its sender's client sends it again.
pub(crate) fn hidden(text: &str) -> &str {
    if input(text).is_some() { HIDDEN } else { text }
}

/// Note one request in its durable record: that it began, or what came of it. Returns what was known.
async fn note(store: &Store, source: String, result: Option<Value>) -> Result<Value> {
    store
        .write(Mutation::Command(Box::new(Change::Trial {
            source,
            profile: "secret".into(),
            result,
        })))
        .await
}

async fn key(conn: &mut SqliteConnection, event: i64) -> Result<(String, String)> {
    Ok(
        sqlx::query_as("SELECT bot_stage,source_key FROM events WHERE id=?")
            .bind(event)
            .fetch_one(conn)
            .await?,
    )
}

/// Drop a value whose command has its answer.
pub(super) async fn settled(store: &Store, event: i64) {
    if let Ok(mut reader) = store.readers().acquire().await
        && let Ok(key) = key(&mut reader, event).await
    {
        waiting().held.remove(&key);
    }
}

/// Whether what follows `/ai secret` can hold no value.
pub(super) fn plain(rest: &str) -> bool {
    input(&format!("/ai secret {rest}")).is_none()
}

/// The answer to `/ai secret …` in the sender's own words. It never repeats what was typed.
pub(super) async fn receive(store: &Store, who: &Caller, rest: &str) -> Result<String> {
    let (action, name) = word(rest);
    let named = action.to_ascii_lowercase();
    if plain(rest) {
        return match named.as_str() {
            "list" | "delete" if !who.private => Err(said(format!(
                "“secret {named}”的结果含私人内容，只在私聊里返回。"
            ))),
            "list" => run(store, who, &named, name).await,
            "cancel" => Ok("没有暂存的密钥。".into()),
            _ => Ok("用法：/ai secret set 名称 值。".into()),
        };
    }
    let text = if !who.private {
        "只接受本人私聊设置密钥，未保存。".into()
    } else {
        let earlier = note(store, who.source(), None).await?;
        if let Some(text) = earlier["result"]["text"].as_str() {
            text.to_owned()
        } else {
            let text = first(store, who, earlier["new"] == true).await?;
            note(store, who.source(), Some(json!({"text":text}))).await?;
            text
        }
    };
    Ok(format!("{text}{REMINDER}"))
}

/// The answer to a value no answer is on record for. `new` when the request never began before.
async fn first(store: &Store, who: &Caller, new: bool) -> Result<String> {
    let (key, saved) = {
        let mut reader = store.readers().acquire().await?;
        (
            key(&mut reader, who.event).await?,
            domain::settled(&mut reader, &who.actor, &who.request()).await?,
        )
    };
    let given = waiting().held.get(&key).map(|(_, given)| given.clone());
    let result = match (given, saved) {
        (_, Some(saved)) => applied(&saved),
        (Some(given), None) => save(store, who, &given).await,
        (None, None) if new => {
            Ok("没有收到可以保存的内容，未保存。请重新发送 /ai secret set 名称 值。".into())
        }
        (None, None) => Ok("上次没有执行完，保存结果尚未确认。请先用 /ai secret list 查看（模型密钥看 /ai admin model show），没有生效就重新发送。".into()),
    };
    Ok(result.unwrap_or_else(|error| super::refusal(error.as_ref())))
}

async fn save(store: &Store, who: &Caller, given: &str) -> Result<String> {
    let (action, rest) = word(given);
    match action.to_ascii_lowercase().as_str() {
        action @ ("auto" | "use" | "model" | "provider" | "connection" | "semantic"
        | "embedding") => model_key(store, who, action, rest).await,
        // Whatever followed the word was hidden, and nothing is waiting for it.
        "cancel" => Ok("没有暂存的密钥。".into()),
        "set" => {
            let (name, value) = word(rest);
            if value.is_empty() {
                return Ok("用法：/ai secret set 名称 值。".into());
            }
            // The one write of the command credentials, under the writers' lock (src/privacy/secrets.rs).
            secrets::save(store, &who.actor, name, value)
                .await
                .map_err(|error| said(refused(&error.to_string())))?;
            Ok("密钥已保存。".into())
        }
        _ => Ok("用法：/ai secret set 名称 值。".into()),
    }
}

/// Upstream's words for the codes a refused save has.
fn refused(code: &str) -> &'static str {
    match code {
        "invalid_name" => "名称用大写英文字母开头，后接大写字母、数字或下划线。",
        "short_secret" => "密钥太短，遮盖时会误删正常输出，至少需要四个字符。",
        "invalid_value" => "密钥必须是单行文本。",
        "secret_file_full" => "密钥文件容量不足。",
        "secret_owner_required" => "需要当前可用的本人身份。",
        _ => "无法访问私有密钥文件。",
    }
}

pub(super) async fn owners(store: &Store, who: &Caller) -> Result<Vec<String>> {
    family(store, &who.root).await
}
/// A person and the people merged into them, the person first.
pub(super) async fn family(store: &Store, root: &str) -> Result<Vec<String>> {
    Ok(sqlx::query_scalar(
        "SELECT id FROM persons WHERE coalesce(current_root,id)=?1 ORDER BY id<>?1,id",
    )
    .bind(root)
    .fetch_all(store.readers())
    .await?)
}

/// `secret list` for the sender alone.
pub(super) async fn run(store: &Store, who: &Caller, name: &str, rest: &str) -> Result<String> {
    manage(store, &owners(store, who).await?, name, rest).await
}
pub(super) async fn manage(
    store: &Store,
    owners: &[String],
    name: &str,
    rest: &str,
) -> Result<String> {
    match (name, rest.trim()) {
        ("list", "") => {
            let path = store.command_secrets.clone().ok_or_else(unavailable)?;
            let owners = owners.to_vec();
            let removed = secrets::removed(store).await?;
            let names =
                tokio::task::spawn_blocking(move || secrets::names(&path, &owners, &removed))
                    .await??;
            if names.is_empty() {
                return Ok("没有密钥。".into());
            }
            Ok(names
                .iter()
                .map(|(name, used)| {
                    format!("{name}  最近使用 {}", used.as_deref().unwrap_or("未使用"))
                })
                .collect::<Vec<_>>()
                .join("\n"))
        }
        _ => Err(said(format!("用法：secret {name}"))),
    }
}

/// The saves a `secret delete` means, before the writer deletes them with the command's answer.
pub(super) async fn chosen(store: &Store, owners: &[String], rest: &str) -> Result<Vec<String>> {
    match rest.trim() {
        "" => Err(said("用法：secret delete <名称>")),
        name => secrets::saves(store, owners, name)
            .await
            .map_err(|_| said("无法访问私有密钥文件。")),
    }
}
pub(super) async fn delete(conn: &mut SqliteConnection, saves: &[String]) -> Result<&'static str> {
    Ok(if secrets::delete(conn, saves).await? {
        "密钥已删除，后续命令不能再用。需要时请重新设置。"
    } else {
        "没有这个名称的密钥。"
    })
}
/// Take deleted saves out of the files now. What cannot be reached is tried again until it can.
pub(super) async fn clean(store: &Store) {
    let _ = secrets::clear(store).await;
}

const PROTOCOLS: [&str; 4] = [
    "chat_completions",
    "responses",
    "anthropic_messages",
    "gemini",
];
fn provider_guide() -> String {
    format!(
        "手动预设用 /ai secret provider <新配置名> <供应商> <型号> <密钥>。自定义地址用 /ai secret provider <新配置名> custom <型号> <协议> <地址> <密钥>。协议可选 {}。",
        PROTOCOLS.join("、")
    )
}
fn guide() -> super::Failure {
    said(format!(
        "{}换密钥用 /ai secret model <配置名> <密钥>、/ai secret connection <embedding|vision|asr|search> <密钥> 或 /ai secret semantic <连接名> <密钥>。新建兼容向量连接用 /ai secret embedding <基础地址> <模型名> <维度> <密钥>。不要把密钥放进工具参数。手动填值后可另行试连。",
        provider_guide()
    ))
}

fn plain_address(address: &str) -> Result<()> {
    let good = reqwest::Url::parse(address).is_ok_and(|url| {
        matches!(url.scheme(), "http" | "https")
            && url.host_str().is_some()
            && url.username().is_empty()
            && url.password().is_none()
            && url.query().is_none()
            && url.fragment().is_none()
    });
    if good {
        Ok(())
    } else {
        Err(said("请使用不含认证信息、查询参数或片段的 HTTP(S) 地址。"))
    }
}

/// The protocol and base address a custom address means. A complete request address says its protocol.
fn endpoint(address: &str, model: &str, protocol: Option<&str>) -> Result<(String, String)> {
    plain_address(address)?;
    let root = address.trim_end_matches('/');
    let model = model.strip_prefix("models/").unwrap_or(model);
    for (wire, path) in [
        ("chat_completions", "/chat/completions".to_owned()),
        ("responses", "/responses".to_owned()),
        ("anthropic_messages", "/messages".to_owned()),
        ("gemini", format!("/models/{model}:generateContent")),
    ] {
        if let Some(base) = root.strip_suffix(path.as_str()) {
            if protocol.is_some_and(|asked| asked != wire) {
                return Err(said("协议与完整地址不一致。"));
            }
            return Ok((wire.into(), base.into()));
        }
    }
    match protocol {
        Some(asked) if PROTOCOLS.contains(&asked) => Ok((asked.into(), root.into())),
        _ => Err(said("请指定协议和基础地址。")),
    }
}

/// A new chat connection. A custom address never inherits a preset's key.
fn connection(
    presets: &Value,
    vendor: &str,
    model: &str,
    custom: Option<(String, String)>,
) -> Result<Value> {
    let (provider, protocol, address, alias) = if let Some((protocol, address)) = custom {
        ("openai_compatible", protocol, address, String::new())
    } else {
        let text = |preset: &Value, key: &str| preset[key].as_str().unwrap_or("").to_owned();
        let preset = presets
            .as_array()
            .into_iter()
            .flatten()
            .find(|p| p["provider"] == vendor && !text(p, "default_base_url").is_empty())
            .ok_or_else(|| said(provider_guide()))?;
        (
            vendor,
            text(preset, "protocol"),
            text(preset, "default_base_url"),
            text(preset, "api_key_env_suggestion"),
        )
    };
    Ok(
        json!({"provider":provider,"protocol":protocol,"model":model,"base_url":address,"api_key_env":alias,
            "timeout_seconds":600.0,"max_retries":2,"default_temperature":0.7,"default_max_output_tokens":8192,
            "capabilities":[],"structured_output_mode":"text_json"}),
    )
}

/// Every place in a model document that names a key, as (kind, name, field).
fn slots(document: &Value) -> Vec<(&'static str, String, &'static str)> {
    let mut found = Vec::new();
    for (kind, items) in [
        ("model", &document["profiles"]),
        ("semantic", &document["semantic_observation"]["connections"]),
    ] {
        for name in items.as_object().into_iter().flat_map(|items| items.keys()) {
            found.push((kind, name.clone(), "api_key_env"));
        }
    }
    for name in ["embedding", "vision", "asr", "search"] {
        if document[name].is_object() {
            let field = if name == "search" {
                "tavily_api_key_env"
            } else {
                "api_key_env"
            };
            found.push(("connection", name.into(), field));
        }
    }
    found
}
fn at<'a>(document: &'a mut Value, kind: &str, name: &str) -> &'a mut Value {
    match kind {
        "model" => &mut document["profiles"][name],
        "semantic" => &mut document["semantic_observation"]["connections"][name],
        _ => &mut document[name],
    }
}

/// The environment name this key is saved under. A name another connection uses too, or one the operator
/// chose, is left alone: the connection gets a private one.
fn alias(document: &mut Value, kind: &str, name: &str, fresh: String) -> Result<String> {
    let all = slots(document);
    let (_, _, field) = *all
        .iter()
        .find(|(k, n, _)| *k == kind && n == name)
        .ok_or_else(|| said("没有这项配置。请先用 /ai admin model show 查看可选名称。"))?;
    let current = at(document, kind, name)[field]
        .as_str()
        .unwrap_or("")
        .to_owned();
    let shared = all
        .iter()
        .filter(|(k, n, f)| at(document, k, n)[*f] == current.as_str())
        .count();
    if current.starts_with("YUKI_PRIVATE_") && shared == 1 {
        return Ok(current);
    }
    at(document, kind, name)[field] = json!(fresh);
    Ok(fresh)
}

/// Save one model key through the ordinary versioned configuration write, under the sender's authority.
async fn model_key(store: &Store, who: &Caller, action: &str, rest: &str) -> Result<String> {
    if !who.admin {
        return Err(said("配置模型密钥只限超级管理员本人私聊。"));
    }
    let parts: Vec<&str> = rest.split_whitespace().collect();
    let (kind, name) = match (action, &parts[..]) {
        ("embedding", [_, _, _, _]) => ("connection", "embedding"),
        ("provider", [name, _, _, _] | [name, "custom", _, _, _, _]) => ("model", *name),
        ("auto", [address, _, _]) if address.contains("://") => ("model", "custom"),
        ("auto", [vendor, _, _]) => ("model", *vendor),
        ("model" | "semantic" | "connection", [name, _]) => (action, *name),
        _ => return Err(guide()),
    };
    let authority = || Authority::Chat(who.execution.clone());
    let result = {
        let view = domain::invoke(
            store,
            Request::Read(authority(), "model.read".into(), json!({})),
        )
        .await?;
        if view["valid"] != true {
            return Err(said("当前模型配置有误，未保存。"));
        }
        let mut document = view["document"].clone();
        match (action, &parts[..]) {
            ("embedding", [address, model, dimensions, _]) => {
                if document["embedding"].is_object() {
                    return Err(said(
                        "已有向量连接。换密钥请用 /ai secret connection embedding <密钥>。",
                    ));
                }
                plain_address(address)?;
                let dimensions: u32 = dimensions.parse().map_err(|_| guide())?;
                document["embedding"] = json!({"base_url":address,"model":model,"dimensions":dimensions,
                    "provider":"openai_compatible"});
            }
            ("provider" | "auto", _) => {
                if document["profiles"].get(name).is_some() {
                    return Err(said("已有同名配置。请另取名。"));
                }
                let guided = |error: super::Failure| said(format!("{error}{}", provider_guide()));
                let (vendor, model, custom) = match (action, &parts[..]) {
                    ("auto", [address, model, _]) if address.contains("://") => (
                        "custom",
                        *model,
                        Some(endpoint(address, model, None).map_err(guided)?),
                    ),
                    ("auto", [vendor, model, _]) | (_, [_, vendor, model, _]) => {
                        (*vendor, *model, None)
                    }
                    (_, [_, _, model, protocol, address, _]) => (
                        "custom",
                        *model,
                        Some(endpoint(address, model, Some(protocol)).map_err(guided)?),
                    ),
                    _ => return Err(guide()),
                };
                document["profiles"][name] =
                    connection(&view["provider_presets"], vendor, model, custom)?;
            }
            _ => {}
        }
        let hash = crate::memory::scope::hash(&json!(["model-key", who.event, kind, name]));
        let fresh = format!("YUKI_PRIVATE_{}", hash[..32].to_uppercase());
        let alias = alias(&mut document, kind, name, fresh)?;
        let value = parts.last().ok_or_else(guide)?;
        domain::save(
            store,
            authority(),
            "model.apply".into(),
            json!({"request_id":who.request(),"expected_revision":view["revision"],"document":document,
                "api_keys":{alias:value}}),
        )
        .await?
    };
    applied(&result)
}

/// What a model key's write came to.
fn applied(result: &Value) -> Result<String> {
    if result["success"] == false {
        return Err(said(
            "保存结果尚未确认。请先查看 /ai admin model show 和操作记录。",
        ));
    }
    Ok(
        if result["effective_state"]["status"] == "saved_pending_restart" {
            "密钥已保存，重启后生效。"
        } else {
            "密钥已保存，配置已加载。"
        }
        .into(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(source: &str, text: &str) -> Frame {
        serde_json::from_value(
            json!({"source":source,"native_id":"1","account":"a","bot_stage":"mask-test",
            "space":null,"topic":null,"occurred":null,"observed":1,"kind":"message",
            "segments":[{"type":"text","text":text}],"text":text}),
        )
        .unwrap()
    }
    fn held(stage: &str, source: &str) -> Option<String> {
        waiting()
            .held
            .get(&(stage.to_owned(), source.to_owned()))
            .map(|(_, given)| given.clone())
    }

    #[test]
    fn a_typed_value_leaves_the_message_before_anything_stores_it() {
        let canary = "fixture-canary-value";
        let mut sent = frame("one", &format!(" /AI Secret  set KEY {canary} two"));
        let given = mask(&mut sent);
        assert!(!serde_json::to_string(&sent).unwrap().contains(canary));
        assert_eq!(given, Some(format!("set KEY {canary} two")));
        // The same message again is the same frame.
        let mut again = frame("one", &format!(" /AI Secret  set KEY {canary} two"));
        mask(&mut again);
        assert!(sent == again);
        for (source, kind, space) in [("edit", "edit", None), ("group", "message", Some("g"))] {
            let mut other = frame(source, &format!("/ai secret set KEY {canary}"));
            other.kind = serde_json::from_value(json!(kind)).unwrap();
            other.space = space.map(str::to_owned);
            let given = mask(&mut other);
            assert!(!serde_json::to_string(&other).unwrap().contains(canary));
            assert_eq!((given, held("mask-test", source)), (None, None));
        }
        let mut admin = frame("admin", &format!("/ai admin secret set KEY {canary}"));
        let given = mask(&mut admin);
        assert_eq!((admin.text.as_deref(), given), (Some(HIDDEN), None));
        let mut quoting = frame("quote", "see above");
        quoting.segments.insert(
            0,
            serde_json::from_value(json!({"type":"reply","native_id":"9",
                "snapshot":{"text":format!("/ai secret set KEY {canary}"),"segments":[canary],"attachments":[]}}))
            .unwrap(),
        );
        mask(&mut quoting);
        assert!(!serde_json::to_string(&quoting).unwrap().contains(canary));
        assert_eq!(quoting.text.as_deref(), Some("see above"));
    }

    #[test]
    fn a_value_is_hidden_however_the_line_was_written() {
        let canary = "fixture-canary-value";
        for start in [
            "／ＡＩ　Ｓｅｃｒｅｔ",
            "\u{feff}/ai\u{200b} secret",
            "/ai@yuki_bot secret",
            "@yuki_bot /ai secret",
            "[提及Agent] [提及100] /ai secret",
            "[CQ:reply,id=1][CQ:at,qq=100] /ai\u{3000}secret",
        ] {
            let mut sent = frame("wide", &format!("{start} set KEY {canary}"));
            assert_eq!(
                mask(&mut sent),
                Some(format!("set KEY {canary}")),
                "{start}"
            );
            assert!(!serde_json::to_string(&sent).unwrap().contains(canary));
        }
        // Several segments, a mention before them and a picture after them.
        let mut parts = frame("parts", "");
        parts.segments = serde_json::from_value(json!([
            {"type":"mention","native":"100","label":"@y"},{"type":"text","text":" /ai sec"},
            {"type":"text","text":format!("ret set KEY {canary}")},
            {"type":"media","kind":"image","reference":"r"}]))
        .unwrap();
        parts.text = Some(format!(
            "[提及Agent] /ai secret set KEY {canary} [图片附件0]"
        ));
        assert_eq!(mask(&mut parts), Some(format!("set KEY {canary}")));
        assert!(!serde_json::to_string(&parts).unwrap().contains(canary));
    }

    #[test]
    fn a_fetched_message_does_not_show_a_typed_value() {
        let canary = "fixture-canary-value";
        let mut fetched = json!({"messages":[{"raw_message":format!("[CQ:at,qq=1] /ai secret set K {canary}"),
            "message":[{"type":"at","data":{"qq":"1"}},{"type":"text","data":{"text":" /ai secret set K "}},
                {"type":"text","data":{"text":canary}}]},
            {"message":[{"type":"text","data":{"text":"hello"}}]}]});
        scrub(&mut fetched);
        assert!(!fetched.to_string().contains(canary));
        assert_eq!(
            fetched["messages"][1]["message"][0]["data"]["text"],
            "hello"
        );
    }

    #[test]
    fn a_full_place_gives_way_to_a_new_message_only() {
        let key = |n: &str| ("hold-test".to_owned(), n.to_owned());
        let mut place = Waiting::default();
        for n in 0..MOST {
            place.hold(key(&n.to_string()), "set KEY value");
            place.admitted(true);
            // The next one is later on every clock.
            std::thread::sleep(Duration::from_millis(1));
        }
        assert_eq!(place.held.len(), MOST);
        // An admission that is rolled back takes nobody's place.
        place.hold(key("lost"), "set KEY value");
        assert!(place.held.contains_key(&key("0")));
        place.admitted(false);
        assert_eq!(place.held.len(), MOST);
        assert!(place.held.contains_key(&key("0")) && !place.held.contains_key(&key("lost")));
        place.hold(key("new"), "set KEY other");
        place.admitted(true);
        assert_eq!(place.held.len(), MOST);
        assert_eq!(place.held[&key("new")].1, "set KEY other");
        assert!(!place.held.contains_key(&key("0")) && place.held.contains_key(&key("1")));
    }

    #[test]
    fn only_lines_that_may_hold_a_value_are_hidden() {
        for text in [
            "/ai secret",
            "/ai secret list",
            "/ai secret cancel",
            "/ai secret delete MY_KEY",
            "/ai admin secret list",
            "/ai admin secret delete MY_KEY",
            "tell me a /ai secret set A value",
            "/ai secrets set",
        ] {
            assert_eq!(hidden(text), text);
        }
        for text in [
            "/ai secret set A value",
            "/ai secret delete sk-value",
            "/ai secret list value",
            "/ai secret sk-value",
            "/ai\nsecret\nset A value",
            "/ai secret auto https://example.org/v1 m sk-value",
        ] {
            assert_eq!(hidden(text), HIDDEN);
        }
    }

    #[test]
    fn a_custom_address_says_its_protocol_or_is_told_one() {
        let ok = |address, protocol| endpoint(address, "m", protocol).unwrap();
        let pair = |a: &str, b: &str| (a.to_owned(), b.to_owned());
        assert_eq!(
            ok("https://x.org/v1/chat/completions", None),
            pair("chat_completions", "https://x.org/v1")
        );
        assert_eq!(
            ok("https://x.org/v1beta/models/m:generateContent", None),
            pair("gemini", "https://x.org/v1beta")
        );
        assert_eq!(
            ok("https://x.org/v1/", Some("responses")),
            pair("responses", "https://x.org/v1")
        );
        assert!(endpoint("https://x.org/v1", "m", None).is_err());
        assert!(endpoint("https://x.org/v1/responses", "m", Some("gemini")).is_err());
        assert!(endpoint("https://u:p@x.org/v1", "m", Some("responses")).is_err());
    }

    #[test]
    fn a_key_takes_a_private_name_unless_it_already_has_its_own() {
        let mut document = json!({"profiles":{"a":{"api_key_env":"OPENAI_API_KEY"},"b":{"api_key_env":"YUKI_PRIVATE_1"},
            "c":{"api_key_env":"YUKI_PRIVATE_2"},"d":{"api_key_env":"YUKI_PRIVATE_2"}},"search":{}});
        let mut name = |kind, name| alias(&mut document, kind, name, "YUKI_PRIVATE_N".into());
        assert_eq!(name("model", "b").unwrap(), "YUKI_PRIVATE_1");
        assert_eq!(name("model", "a").unwrap(), "YUKI_PRIVATE_N");
        assert_eq!(name("model", "c").unwrap(), "YUKI_PRIVATE_N");
        assert!(name("model", "missing").is_err());
        assert!(name("connection", "embedding").is_err());
        assert_eq!(name("connection", "search").unwrap(), "YUKI_PRIVATE_N");
        assert_eq!(document["search"]["tavily_api_key_env"], "YUKI_PRIVATE_N");
        assert_eq!(document["profiles"]["d"]["api_key_env"], "YUKI_PRIVATE_2");
    }
}
