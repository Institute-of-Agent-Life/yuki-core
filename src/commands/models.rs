//! `/ai admin model`: what answers, and changing it in the model file.
//!
//! A change names the places of the file it touches with the values it replaces, so it is refused
//! when the file moved on, and `undo` and `model rollback` apply the same places the other way round.
mod connections;
mod input;
mod parameters;

use super::{
    Caller, Failure,
    catalog::word,
    coded,
    run::{Answer, Call, need, pretty},
    said, unavailable,
};
use crate::{
    Result,
    model::profile_store::{self, Request, images, probe, task_supported},
};
use serde_json::{Map, Value, json};
use sqlx::Row;

const CHAT: &str = "chat_agent";
const IMAGE: &str = "image_generation";
const UNDO: &str = "undo";
const ROLLBACK: &str = "model rollback";
const NO_PLAN: &str = "这个版本不能登录 ChatGPT 订阅，没有可设置的订阅账户。请用 API 连接。";

/// The saved model file as a command reads it.
struct File {
    view: Value,
}
impl File {
    async fn read(call: &Call<'_>) -> Result<Self> {
        let view = profile_store::invoke(call.store, Request::Raw(call.authority())).await?;
        Ok(Self { view })
    }
    fn raw(&self) -> &Value {
        &self.view["raw"]
    }
    fn names(&self) -> Vec<&str> {
        self.raw()["profiles"]
            .as_object()
            .into_iter()
            .flatten()
            .map(|(name, _)| name.as_str())
            .collect()
    }
    fn profile(&self, name: &str) -> Result<&Value> {
        let name = need(name, "模型配置名")?;
        self.raw()["profiles"].get(name).ok_or_else(|| {
            let asked: String = name.chars().take(60).collect();
            let mut names = self.names();
            names.sort_unstable();
            names.truncate(20);
            coded(
                "usage",
                format!("没有“{asked}”这个模型配置。已配置：{}。", names.join("、")),
            )
        })
    }
    /// A profile that may answer a chat, which always offers tools.
    fn chats(&self, name: &str) -> Result<&Value> {
        let profile = self.profile(name)?;
        if !declares(profile, "tools") {
            return Err(coded(
                "model_without_tools",
                format!("{name} 没有声明工具能力，不能用来聊天。没有修改。"),
            ));
        }
        Ok(profile)
    }
    fn head(&self, task: &str) -> Option<&str> {
        self.raw()["routes"][task].as_str()
    }
    fn main(&self) -> &str {
        self.head(CHAT).unwrap_or_default()
    }
    fn spares(&self, task: &str) -> Vec<&str> {
        self.raw()["fallbacks"][task]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
            .collect()
    }
    fn chain(&self, task: &str) -> Vec<&str> {
        self.head(task)
            .into_iter()
            .chain(self.spares(task))
            .collect()
    }
    fn at(&self, path: &[&str]) -> Value {
        let mut value = self.raw();
        for name in path {
            value = &value[*name];
        }
        value.clone()
    }
    /// One place set to a value, or removed. None when it already is so.
    fn set(&self, path: &[&str], after: Value) -> Option<Value> {
        let before = self.at(path);
        (before != after).then(|| json!({"path":path,"before":before,"after":after}))
    }
    fn route(&self, task: &str, head: Option<&str>, spares: &[&str]) -> Vec<Value> {
        let after = if spares.is_empty() {
            Value::Null
        } else {
            json!(spares)
        };
        let same = self.spares(task) == spares;
        [
            self.set(&["routes", task], json!(head)),
            self.set(&["fallbacks", task], after).filter(|_| !same),
        ]
        .into_iter()
        .flatten()
        .collect()
    }
    /// Why a profile cannot answer after this head, in the words of the refusal.
    fn unfit(&self, task: &str, head: &str, spare: &str) -> Option<String> {
        let profiles = &self.raw()["profiles"];
        let chat = |name: &str| parameters::protocol(&profiles[name]) == "chat_completions";
        if matches!(task, CHAT | "plugin_agent_session") && chat(spare) && !chat(head) {
            return Some(format!(
                "{spare} 用 chat_completions 协议，接不上 {head} 的对话，不能兜底"
            ));
        }
        let mode = profiles[head]["structured_output_mode"]
            .as_str()
            .unwrap_or("function_tool");
        let mut needed = Vec::new();
        if matches!(task, CHAT | "plugin_agent_session") || mode == "function_tool" {
            needed.push("tools");
        }
        if mode == "json_schema" {
            needed.push("structured_output");
        }
        needed.retain(|name| !declares(&profiles[spare], name));
        if !needed.is_empty() {
            return Some(format!("{spare} 缺少 {}，不能兜底", needed.join(", ")));
        }
        (mode == "text_json" && profiles[spare]["protocol"] == "anthropic_messages")
            .then(|| format!("{spare} 的协议不支持 {head} 的输出方式，不能兜底"))
    }
}

fn declares(profile: &Value, capability: &str) -> bool {
    profile["capabilities"]
        .as_array()
        .is_some_and(|all| all.iter().any(|name| name == capability))
}

/// A plan login may chat and never draws.
fn draws(profile: &Value) -> Result<()> {
    if profile["oauth_account"]
        .as_str()
        .is_some_and(|account| !account.is_empty())
    {
        return Err(said("画图只支持 API 连接。没有修改。"));
    }
    Ok(())
}

/// The model of a profile, without what an environment variable holds.
fn model_of(profile: &Value) -> Value {
    if profile.get("model_env").is_some() {
        json!("env")
    } else {
        profile["model"].clone()
    }
}

/// A change ready to be saved.
struct Plan {
    what: String,
    from: Value,
    to: Value,
    undo: String,
    edits: Vec<Value>,
    /// What else its sender should know.
    note: Vec<String>,
    reversible: bool,
    keys: Map<String, Value>,
}
impl Plan {
    fn new(what: impl Into<String>, from: Value, to: Value, edits: Vec<Value>) -> Self {
        Self {
            what: what.into(),
            from,
            to,
            undo: UNDO.into(),
            edits,
            note: Vec::new(),
            reversible: true,
            keys: Map::new(),
        }
    }
    fn undo(mut self, line: impl Into<String>) -> Self {
        self.undo = line.into();
        self
    }
    /// No command takes it back; `why` stands where the command would.
    fn lasting(mut self, why: &str) -> Self {
        self.undo = why.into();
        self.reversible = false;
        self
    }
    async fn save(self, call: &Call<'_>, file: &File) -> Result<Answer> {
        // A route or a connection goes back by its own command, as its answer says.
        let detail = if matches!(self.undo.as_str(), UNDO | ROLLBACK) {
            json!(self.edits)
        } else {
            Value::Null
        };
        if self.edits.is_empty() && self.keys.is_empty() {
            return Ok(Answer::said(format!("{} 没有改变，没有修改。", self.what)));
        }
        let mut change = json!({"what":self.what,"from":self.from,"to":self.to,
            "undo":if self.reversible {call.undo(&self.undo)} else {self.undo.clone()}});
        if !self.note.is_empty() {
            change["note"] = json!(self.note);
        }
        // The answer is kept with the save: a start in between answers from there.
        let answer = json!({"change":change,"detail":detail});
        let mut body = json!({"request_id":call.who.request(),"expected_revision":file.view["revision"],
            "edits":self.edits,"answer":answer});
        if !self.keys.is_empty() {
            body["api_keys"] = Value::Object(self.keys);
        }
        let result = profile_store::edit(call.store, call.authority(), body).await?;
        // The save adds to what goes on record what only it can see.
        match resumed(call).await? {
            Some(answer) => Ok(answer),
            None => saved(answer, &result),
        }
    }
}

/// What a saved change answers.
fn saved(mut answer: Value, result: &Value) -> Result<Answer> {
    let mut change = answer["change"].take();
    change["effective"] = json!(if result["effective_state"]["apply_mode"] == "restart" {
        "重启后生效"
    } else {
        "已立即生效"
    });
    Ok(Answer {
        text: pretty(&json!({"change":change,"result":result}))?,
        detail: answer["detail"].take(),
    })
}

pub(super) fn failure(category: &str) -> &'static str {
    match category {
        "model_unavailable" => "服务商说这个模型不存在，或这个密钥不能用它",
        "refused" => "服务商拒绝了带工具的请求",
        "authentication" => "认证失败，密钥无效或没有权限",
        "rate_limit" => "请求太频繁，服务商限流",
        "quota" => "额度用完",
        "timeout" => "请求超时",
        "unavailable" => "供应商暂时不可用",
        "configuration" => "配置不完整，例如没有填密钥",
        "unsupported" => "这个模型不支持请求里的一项能力",
        _ => "服务商没有返回可用的回答",
    }
}

/// Send one real request with every tool to a profile. It is on record before it leaves, so the
/// message that asked for it never pays twice, and its outcome counts for exactly what was tried.
async fn attempt(call: &Call<'_>, file: &File, name: &str, changes: Value) -> Result<Value> {
    let trial = probe::Trial::of(call.store, name, &changes, &file.view["revision"])?;
    let tried = if changes == json!({}) {
        name.to_owned()
    } else {
        format!("{name} {changes}")
    };
    let record = |result| super::attempted(call.store, call.who, &tried, result);
    let mut earlier = record(None).await?;
    if earlier["new"] != true {
        let mut result = earlier["result"].take();
        if !result["ok"].is_boolean() {
            return Err(said(format!(
                "{name} 的试连已经发出过，结果未知，没有再发，也没有修改。要再试请另发一条消息。"
            )));
        }
        if result["of"] != json!(trial.of) {
            return Err(coded(
                "version_conflict",
                format!(
                    "{name} 的配置或密钥在试连之后变过，那次结果不算数，没有再发，也没有修改。要再试请另发一条消息。"
                ),
            ));
        }
        if let Some(fields) = result.as_object_mut() {
            fields.remove("of");
        }
        return Ok(result);
    }
    let result = trial.send(call.store, call.authority()).await?;
    let mut kept = result.clone();
    kept["of"] = json!(trial.of);
    record(Some(kept)).await?;
    Ok(result)
}

async fn answers(call: &Call<'_>, file: &File, name: &str, changes: Value) -> Result<()> {
    let result = attempt(call, file, name, changes).await?;
    if result["ok"] == true {
        return Ok(());
    }
    let why = failure(result["error_category"].as_str().unwrap_or_default());
    Err(coded(
        "model_test_failed",
        format!("{name} 试连失败：{why}。没有修改，仍用原来的模型。"),
    ))
}

/// The whole answer of a save this request already made.
pub(super) async fn resumed(call: &Call<'_>) -> Result<Option<Answer>> {
    let mut earlier =
        profile_store::resume(call.store, call.authority(), call.who.request()).await?;
    if earlier.is_null() {
        return Ok(None);
    }
    saved(earlier["answer"].take(), &earlier["receipt"]).map(Some)
}

pub(super) async fn run(call: &Call<'_>, name: &str, rest: &str) -> Result<Answer> {
    let words: Vec<&str> = rest.split_whitespace().collect();
    match (name, words.as_slice()) {
        ("plan", _) => {
            return Answer::shown(&json!({"accounts":[],"note":NO_PLAN}));
        }
        ("account" | "bind" | "limit" | "rates", _) | ("provider", [_, "subscription", ..]) => {
            return Err(said(format!("{NO_PLAN}没有修改。")));
        }
        ("provider", []) => return Answer::shown(&parameters::providers()),
        _ => {}
    }
    if !matches!(
        name,
        "show" | "list" | "keys" | "inspect" | "options" | "test" | "discover" | "inventory"
    ) {
        // Asked again after its save, the file already is as this message wanted it.
        if let Some(answer) = resumed(call).await? {
            return Ok(answer);
        }
    }
    let file = File::read(call).await?;
    match (name, words.as_slice()) {
        ("show", _) => show(call, &file).await,
        ("list", _) => Answer::shown(&json!({"profiles":profiles(&file),
            "routes":file.raw()["routes"]})),
        ("image", []) => Answer::shown(&image(call, &file).await?),
        ("image", _) => Err(usage("image")),
        ("keys", _) => Answer::shown(&keys(&file)),
        ("inspect", [name]) => Answer::shown(&parameters::inspect(&file, name)?),
        ("options", [name]) => Answer::shown(&parameters::options(&file, name)?),
        ("inspect" | "options", _) => Err(said("要写一个模型配置名。")),
        ("test", [name]) => {
            file.chats(name)?;
            let mut result = attempt(call, &file, name, json!({})).await?;
            result["note"] = json!(if result["ok"] == true {
                format!("{name} 可用：带全部工具的请求得到了正常回答。没有修改任何配置。")
            } else {
                let category = result["error_category"].as_str().unwrap_or_default();
                format!("{name} 试连失败：{}。", failure(category))
            });
            Answer::shown(&result)
        }
        ("discover", [name] | [name, _]) => {
            file.profile(name)?;
            discover(call, name, words.get(1).copied()).await
        }
        ("use", [name]) => switch(call, &file, name).await,
        ("fallback", [_, ..]) => fallback(call, &file, &words).await,
        ("test" | "use" | "fallback", _) => Err(coded("usage", "要写模型配置名，见 model list。")),
        ("rollback", _) => rollback(call, &file, &words).await,
        ("route", [task, values @ ..]) => route(&file, task, values)?.save(call, &file).await,
        ("route", _) => Err(said(
            "用法：model route <用途> <模型配置名> [备用配置名…]。用途见 model show。",
        )),
        ("search", _) => connections::search(call, &file, &words).await,
        ("connection", _) => connections::connection(call, &file, rest).await,
        ("semantic", _) => connections::semantic(&file, &words),
        ("inventory", _) => input::inventory(call, &file).await,
        ("apply", _) => input::apply(call, &file, rest).await,
        ("add" | "delete" | "provider" | "edit" | "unset" | "effort" | "thinking", _) => {
            let plan = parameters::plan(&file, name, &words)?;
            parameters::check(call, &file, &plan).await?;
            plan.save(call, &file).await
        }
        _ => Err(unavailable()),
    }
}

/// What deleting a profile would do, or why it cannot be.
pub(super) async fn delete_impact(call: &Call<'_>, name: &str) -> Result<(String, String)> {
    let file = File::read(call).await?;
    parameters::deletable(&file, name)?;
    Ok((
        format!("将删除模型配置 {name}，无法撤回。不会删除密钥。"),
        // What is confirmed is the configuration as it was reviewed.
        format!("admin model delete {name} {}", file.view["revision"]),
    ))
}

fn profiles(file: &File) -> Map<String, Value> {
    file.raw()["profiles"]
        .as_object()
        .into_iter()
        .flatten()
        .map(|(name, profile)| {
            let mut shown = json!({"provider":profile["provider"],"model":model_of(profile),
                "connection":"api","protocol":parameters::protocol(profile),
                "thinking_enabled":parameters::value(profile, "thinking_enabled"),
                "reasoning_effort":parameters::value(profile, "reasoning_effort"),
                "can_chat":declares(profile, "tools")});
            shown["thinking_control"] = json!(parameters::control(profile));
            (name.clone(), shown)
        })
        .collect()
}

async fn show(call: &Call<'_>, file: &File) -> Result<Answer> {
    let raw = file.raw();
    let facts = profile_store::fallbacks(call.store).await?;
    let fact = &facts[format!("model_fallback:{CHAT}")];
    let main = file.main();
    let enabled = |name: &str| {
        let connection = &raw[name];
        if connection.is_object() && connection["enabled"] != false {
            connection["model"].clone()
        } else {
            Value::Null
        }
    };
    let routes: Map<String, Value> = raw["routes"]
        .as_object()
        .into_iter()
        .flatten()
        .map(|(task, _)| (task.clone(), json!(file.chain(task))))
        .collect();
    let search = &raw["profiles"][main]["search_connection"];
    Answer::shown(&json!({
        "main":{"profile":main,"model":model_of(&raw["profiles"][main])},
        "fallbacks":file.spares(CHAT),
        // The profile of the latest answer, only when it was not the main one.
        "answering_now":if fact["healthy"] == false {fact["state"].clone()} else {Value::Null},
        "profiles":profiles(file),
        "routes":routes,
        "image_generation":image(call, file).await?,
        "connections":{
            "search":{"backend":raw["search_backend"].as_str().unwrap_or("auto"),
                "mode":raw["profiles"][main]["search_mode"],
                "profile":if search.is_string() {search} else {&raw["search_connection"]}},
            "embedding":enabled("embedding"),"vision":enabled("vision"),"asr":enabled("asr")}
    }))
}

/// Whether the next drawing has a connection with a key.
pub(super) async fn drawing(store: &crate::store::Store) -> Result<&'static str> {
    let route = images::current(store).await?;
    Ok(match route.connections.first() {
        None => "未配置",
        Some(first) if images::credentials(store, first).is_some_and(|c| c.key.is_some()) => {
            "已配置"
        }
        Some(_) => "缺少密钥",
    })
}

/// Which connections draw, in order, as they are loaded now.
async fn image(call: &Call<'_>, file: &File) -> Result<Value> {
    let route = images::current(call.store).await?;
    let explicit = route.head.is_some();
    let usable: Vec<_> = if explicit {
        // One whose key is missing is loaded, and draws nothing until the key is there.
        route
            .connections
            .iter()
            .filter(|c| !images::credentials(call.store, c).is_some_and(|held| held.missing))
            .collect()
    } else {
        route.connections.iter().take(1).collect()
    };
    let names: Vec<String> = match &route.head {
        Some(head) => std::iter::once(head.clone())
            .chain(file.spares(IMAGE).into_iter().map(str::to_owned))
            .collect(),
        None => usable.iter().map(|c| c.id.clone()).collect(),
    };
    let mut chain = Vec::new();
    for name in &names {
        let connection = usable.iter().find(|c| c.id == *name);
        let saved = &file.raw()["profiles"][name.as_str()];
        let model = match connection {
            Some(connection) if saved.get("model_env").is_none() => json!(connection.model),
            _ => model_of(saved),
        };
        let keyed = connection.is_some_and(|connection| {
            images::credentials(call.store, connection).is_some_and(|c| c.key.is_some())
        });
        let mut row = json!({"profile":name,"model":model,"status":match connection {
            Some(_) if keyed => "configured",
            Some(_) => "without_key",
            None => "missing_key",
        }});
        if let Some(connection) = connection {
            for (field, value) in [
                ("edit_model", &connection.edit_model),
                ("aspect", &connection.aspect),
                ("format", &connection.format),
            ] {
                if let Some(value) = value {
                    row[field] = json!(value);
                }
            }
        }
        chain.push(row);
    }
    let first = usable.first().map(|c| c.id.as_str());
    let model = chain
        .iter()
        .find(|row| row["profile"].as_str() == first)
        .map_or(Value::Null, |row| row["model"].clone());
    let mut shown = json!({"mode":if explicit {"explicit"} else {"auto"},"profile":first,
        "model":model,"chain":chain});
    if first.is_none() {
        shown["reason"] = json!(if explicit {
            "指定的画图连接不可用，请检查 API 密钥。"
        } else {
            "没有可自动选择的画图连接，请配置支持画图的 API 密钥。"
        });
    }
    Ok(shown)
}

/// The configuration and field that name a credential, by kind and then name.
fn credentials(raw: &Value) -> Vec<(&'static str, String, &'static str, &Value)> {
    let mut found = Vec::new();
    for (name, profile) in raw["profiles"].as_object().into_iter().flatten() {
        found.push(("model", name.clone(), "api_key_env", profile));
    }
    for name in ["embedding", "vision", "asr", "search"] {
        if raw[name].is_object() {
            let field = if name == "search" {
                "tavily_api_key_env"
            } else {
                "api_key_env"
            };
            found.push(("connection", name.into(), field, &raw[name]));
        }
    }
    for (name, connection) in raw["semantic_observation"]["connections"]
        .as_object()
        .into_iter()
        .flatten()
    {
        found.push(("semantic", name.clone(), "api_key_env", connection));
    }
    found
}

/// Whether each connection has a key, never the key or the name it is kept under.
fn keys(file: &File) -> Value {
    let saved = |kind: &str, name: &str| {
        let list = match kind {
            "model" => "saved_api_key_profiles",
            "connection" => "saved_connection_keys",
            _ => "saved_semantic_keys",
        };
        file.view[list]
            .as_array()
            .is_some_and(|all| all.iter().any(|saved| saved == name))
    };
    let mut shown = json!({"guide":"超管私聊可直接提供地址、模型和密钥，普通正文进入对话和历史。model apply 只引用原文。不要把密钥放进工具参数。填值后可另行试连。",
        "model":{},"connection":{},"semantic":{}});
    for (kind, name, field, item) in credentials(file.raw()) {
        let state = if saved(kind, &name) {
            "已保存"
        } else if item[field].as_str().is_some_and(|alias| !alias.is_empty()) {
            "仅引用"
        } else {
            "未设置"
        };
        shown[kind][name] = json!(state);
    }
    shown
}

async fn discover(call: &Call<'_>, name: &str, page: Option<&str>) -> Result<Answer> {
    const PAGE: usize = 20;
    let page: usize = match page {
        None => 1,
        Some(page) => page
            .parse()
            .ok()
            .filter(|n| (1..=10_000).contains(n))
            .ok_or_else(|| said("页码必须是正整数。"))?,
    };
    let result = probe::run(
        call.store,
        call.authority(),
        "model.discover",
        &json!({"profile_id":name}),
    )
    .await?;
    if let Some(category) = result["error_category"].as_str() {
        let why = match category {
            "authentication" => "认证失败，请检查密钥",
            "rate_limit" => "服务商限流，请稍后再查",
            "quota" => "额度不足",
            "timeout" => "查询超时",
            "protocol" => "服务商返回的模型列表无法解析",
            "unavailable" => "服务商暂时不可用",
            "unsupported" => "服务商不提供模型列表，仍可手动填写模型 ID",
            _ => "连接配置不完整",
        };
        return Err(said(format!("{name}：{why}。")));
    }
    let ids: Vec<&str> = result["models"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|model| model["id"].as_str())
        .collect();
    if ids.is_empty() {
        return Ok(Answer::said(format!("{name} 的服务商没有列出模型。")));
    }
    let shown: Vec<&str> = ids
        .iter()
        .copied()
        .skip((page - 1) * PAGE)
        .take(PAGE)
        .collect();
    if shown.is_empty() {
        return Err(said(format!(
            "没有这一页。服务商列出了 {} 个模型。",
            ids.len()
        )));
    }
    let mut text = format!(
        "{name} 的服务商列出了 {} 个模型。本次查询未试连。\n{}",
        ids.len(),
        shown.join("\n")
    );
    if page * PAGE < ids.len() {
        text.push_str(&format!(
            "\n下一页：{}",
            call.undo(format!("model discover {name} {}", page + 1))
        ));
    }
    Ok(Answer::said(text))
}

fn order(names: &[&str]) -> String {
    if names.is_empty() {
        "无".into()
    } else {
        names.join("、")
    }
}

/// Main and its spares move in one save, after the new main answered a request with tools.
async fn switch(call: &Call<'_>, file: &File, name: &str) -> Result<Answer> {
    file.chats(name)?;
    let old = file.main();
    if old == name {
        return Ok(Answer::said(format!(
            "{name} 已经是主模型，备用顺序不变，没有修改。"
        )));
    }
    let mut kept = Vec::new();
    let mut refused = Vec::new();
    for spare in file.chain(CHAT).into_iter().filter(|spare| *spare != name) {
        match file.unfit(CHAT, name, spare) {
            None => kept.push(spare),
            Some(why) => refused.push(why),
        }
    }
    answers(call, file, name, json!({})).await?;
    let mut plan = Plan::new(
        "主模型",
        json!(old),
        json!(name),
        file.route(CHAT, Some(name), &kept),
    )
    .undo(ROLLBACK);
    plan.note.push(format!("主模型：{old} → {name}"));
    plan.note.push(format!("兜底：{}", order(&kept)));
    plan.note.extend(refused);
    spareless(call, &mut plan, &kept);
    plan.save(call, file).await
}

fn spareless(call: &Call<'_>, plan: &mut Plan, spares: &[&str]) {
    if spares.is_empty() {
        plan.note
            .push("现在没有兜底，主模型出错时无法回答。用 model fallback 加一个。".into());
    }
    plan.note
        .push("新对话立即生效，正在进行的任务沿用原模型和备用顺序。".into());
    plan.note.push(format!("撤回：{}", call.undo(ROLLBACK)));
}

async fn fallback(call: &Call<'_>, file: &File, words: &[&str]) -> Result<Answer> {
    let names = if words == ["none"] { &[][..] } else { words };
    let main = file.main();
    let mut refused = Vec::new();
    for (n, name) in names.iter().enumerate() {
        file.chats(name)?;
        if *name == main {
            return Err(coded("usage", format!("{main} 是主模型，不能同时当兜底。")));
        }
        if names[..n].contains(name) {
            return Err(coded("usage", "同一个模型写了两次。"));
        }
        refused.extend(file.unfit(CHAT, main, name));
    }
    if !refused.is_empty() {
        return Err(coded(
            "fallback_incompatible",
            format!("{}。没有修改。", refused.join("；")),
        ));
    }
    let known = file.spares(CHAT);
    for name in names.iter().filter(|name| !known.contains(name)) {
        answers(call, file, name, json!({})).await?;
    }
    let mut plan = Plan::new(
        "兜底",
        json!(known),
        json!(names),
        file.route(CHAT, Some(main), names),
    )
    .undo(ROLLBACK);
    plan.note.push(format!("主模型：{main}（没变）"));
    plan.note
        .push(format!("兜底：{} → {}", order(&known), order(names)));
    spareless(call, &mut plan, names);
    plan.save(call, file).await
}

fn path(edit: &Value) -> Option<Vec<&str>> {
    edit["path"].as_array()?.iter().map(Value::as_str).collect()
}

/// The same places the other way round.
fn reversed(made: &[Value]) -> Vec<Value> {
    made.iter()
        .rev()
        .map(|edit| {
            let mut back =
                json!({"path":edit["path"],"before":edit["after"],"after":edit["before"]});
            // What tells a profile from another of its name, and where its headers come from.
            for name in ["whole", "headers_of"] {
                if edit[name].is_string() {
                    back[name] = edit[name].clone();
                }
            }
            back
        })
        .collect()
}

/// Whether a change after `made` touched a place of it and still stands. A rollback takes away the change it took
/// back; a profile deleted and made anew under its name is another one, however equal.
fn overtaken(made: &[Value], later: &[(String, Vec<Value>)]) -> bool {
    let places = |edits: &[Value]| -> Vec<(Value, Value, Value)> {
        let place = |edit: &Value| {
            (
                edit["path"].clone(),
                edit["before"].clone(),
                edit["after"].clone(),
            )
        };
        edits.iter().map(place).collect()
    };
    let touches = |edits: &[Value]| {
        edits.iter().filter_map(path).any(|one| {
            made.iter()
                .filter_map(path)
                .any(|other| one.iter().zip(&other).all(|(a, b)| a == b))
        })
    };
    let mut standing: Vec<&[Value]> = Vec::new();
    for (command, edits) in later.iter().filter(|(_, edits)| touches(edits)) {
        let back = standing
            .iter()
            .rposition(|one| command == ROLLBACK && places(&reversed(one)) == places(edits));
        match back {
            Some(index) => {
                standing.remove(index);
            }
            None => standing.push(edits),
        }
    }
    !standing.is_empty()
}

/// Back over a recorded change: the one `undo` named, else the latest change of who answers. It asks
/// no model, for it is the last resort when none answers.
async fn rollback(call: &Call<'_>, file: &File, words: &[&str]) -> Result<Answer> {
    let number: Option<i64> = words
        .first()
        .map(|n| n.parse().map_err(|_| said("变更编号是数字。")))
        .transpose()?;
    let row = sqlx::query(
        "SELECT c.command,c.target,c.before,c.after,json_extract(c.detail,'$.model') AS model FROM chat_changes c
         WHERE json_type(c.detail,'$.model')='array' AND CASE WHEN ?1 IS NULL THEN EXISTS(
           SELECT 1 FROM json_each(c.detail,'$.model') e WHERE json_extract(e.value,'$.path[1]')='chat_agent')
          ELSE c.id=?1 END ORDER BY c.id DESC LIMIT 1",
    )
    .bind(number)
    .fetch_optional(call.store.readers())
    .await?
    .ok_or_else(|| {
        coded(
            "nothing_to_roll_back",
            "还没有用命令切换过模型，没有可撤回的。",
        )
    })?;
    let made: Vec<Value> = serde_json::from_str(row.try_get("model")?)?;
    if let Some(number) = number {
        let rows: Vec<(String, String)> = sqlx::query_as(
            "SELECT command,json_extract(detail,'$.model') FROM chat_changes
             WHERE id>? AND json_type(detail,'$.model')='array' ORDER BY id",
        )
        .bind(number)
        .fetch_all(call.store.readers())
        .await?;
        let later: Vec<(String, Vec<Value>)> = rows
            .into_iter()
            .map(|(command, edits)| Ok((command, serde_json::from_str(&edits)?)))
            .collect::<Result<_>>()?;
        if overtaken(&made, &later) {
            return Err(super::changes::conflict("这里后来又改过，没有覆盖。"));
        }
    }
    let edits = reversed(&made);
    // Taking an addition back deletes the configuration, unless something came to use it since.
    if let [edit] = edits.as_slice()
        && let Some(["profiles", name]) = path(edit).as_deref()
        && edit["after"].is_null()
    {
        parameters::deletable(file, name)?;
    }
    let value =
        |name: &str| -> Result<Value> { Ok(serde_json::from_str(row.try_get::<&str, _>(name)?)?) };
    let command: &str = row.try_get("command")?;
    let mut plan = Plan::new(
        format!("撤回 {command}"),
        value("after")?,
        value("before")?,
        edits,
    )
    .undo(if number.is_some() { UNDO } else { ROLLBACK });
    if let Some(edit) = plan
        .edits
        .iter()
        .find(|edit| matches!(path(edit).as_deref(), Some(["routes", CHAT])))
    {
        let shown = |value: &Value| value.as_str().unwrap_or_default().to_owned();
        let line = format!(
            "主模型：{} → {}",
            shown(&edit["before"]),
            shown(&edit["after"])
        );
        plan.note.push(line);
    }
    // What answered before is put back untried: this must work while no model answers.
    parameters::keeps_tools(file, &plan)?;
    plan.save(call, file).await
}

fn route(file: &File, task: &str, values: &[&str]) -> Result<Plan> {
    let Some(first) = values.first() else {
        return Err(said("要写模型配置名，见 model list。"));
    };
    if task == "search" {
        return connections::profile_search(file, file.main(), values, true);
    }
    if matches!(task, "embedding" | "vision" | "asr") {
        return connections::model(file, task, values);
    }
    if task == CHAT || task != IMAGE && !task_supported(task) {
        return Err(said(
            "没有这个非聊天用途。聊天用 model use，其他用途见 model show。",
        ));
    }
    let mut before = file.chain(task);
    if before.is_empty() {
        before.push("auto");
    }
    let edits = if task == IMAGE && values == ["auto"] {
        file.route(task, None, &[])
    } else {
        for (n, name) in values.iter().enumerate() {
            let profile = file.profile(name)?;
            if task == IMAGE {
                draws(profile)?;
            }
            if task == "plugin_agent_session" && !declares(profile, "tools") {
                return Err(said(format!("{name} 没有声明工具能力，不能用于 {task}。")));
            }
            if values[..n].contains(name) {
                return Err(said("同一个模型写了两次。"));
            }
            if n > 0
                && task != IMAGE
                && let Some(why) = file.unfit(task, first, name)
            {
                return Err(said(format!("{why}。没有修改。")));
            }
        }
        file.route(task, Some(*first), &values[1..])
    };
    let undo = format!("model route {task} {}", before.join(" "));
    Ok(Plan::new(format!("用途 {task}"), json!(before), json!(values), edits).undo(undo))
}

/// The messages of the sender this command may quote: the one that asked, and what the Work it runs
/// in received from them in the same private conversation.
async fn own_words(call: &Call<'_>) -> Result<Vec<(i64, String)>> {
    let who: &Caller = call.who;
    if !who.admin || !who.private {
        return Err(said("只接受超级管理员本人私聊。"));
    }
    let rows = sqlx::query(
        "SELECT e.id,e.envelope FROM events e JOIN persons p ON p.id=e.raw_actor
         WHERE (e.id=?1 OR e.id IN(SELECT s.event FROM work_sources s JOIN executions x ON x.work_id=s.work WHERE x.id=?2))
          AND e.entry_id=?3 AND coalesce(p.current_root,p.id)=?4 AND json_extract(e.envelope,'$.kind')='message'
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id) ORDER BY e.id",
    )
    .bind(who.event)
    .bind(&who.execution)
    .bind(&who.entry)
    .bind(&who.root)
    .fetch_all(call.store.readers())
    .await?;
    let mut own = Vec::new();
    for row in rows {
        let text = super::text(&serde_json::from_str(row.try_get("envelope")?)?);
        if !text.trim().is_empty() {
            own.push((row.try_get("id")?, text));
        }
    }
    if !own.iter().any(|(id, _)| *id == who.event) {
        return Err(said("原委托已变更或不属于本次私聊，请本人重新说明。"));
    }
    Ok(own)
}

fn usage(line: &str) -> Failure {
    said(format!("用法：model {line}"))
}

/// What follows this many words, for a value that keeps its spaces.
fn after(text: &str, words: usize) -> &str {
    (0..words).fold(text, |rest, _| word(rest).1)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_numbered_rollback_sees_what_later_changes_left() {
        let edit = |path: Value, before: Value, after: Value| {
            vec![json!({"path":path,"before":before,"after":after})]
        };
        let made = |command: &str, edits: &[Value]| (command.to_owned(), edits.to_vec());
        let profile = json!({"model":"spare-model"});
        let mut added = edit(json!(["profiles", "spare"]), Value::Null, profile);
        added[0]["whole"] = json!("digest");
        added[0]["headers_of"] = json!("head");
        let model = edit(
            json!(["profiles", "spare", "model"]),
            json!("spare-model"),
            json!("other"),
        );
        let route = edit(
            json!(["fallbacks", "chat_agent"]),
            Value::Null,
            json!(["spare"]),
        );
        let deleted = reversed(&added);
        assert_eq!(reversed(&deleted), added);
        assert!(!overtaken(&added, &[]));
        // Another place, and a change that was taken back.
        assert!(!overtaken(&added, &[made("model fallback", &route)]));
        let edited = made("model edit", &model);
        assert!(overtaken(&added, std::slice::from_ref(&edited)));
        assert!(!overtaken(
            &added,
            &[edited, made(ROLLBACK, &reversed(&model))]
        ));
        // Taken back itself, then made again as it was.
        let gone = made(ROLLBACK, &deleted);
        assert!(overtaken(
            &added,
            &[gone.clone(), made("model add", &added)]
        ));
        assert!(!overtaken(&deleted, &[made(ROLLBACK, &added), gone]));
    }
}
