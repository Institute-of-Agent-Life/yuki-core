//! Commands of the shared management domain, and reads that need no writer.
use super::{Caller, Found, catalog::word, said, unavailable};
use crate::{
    Result,
    operator::{
        config::Authority,
        domain::{self, Request},
    },
    store::Store,
};
use serde_json::{Map, Value, json};

const PAGE: i64 = 20;

struct Call<'a> {
    store: &'a Store,
    who: &'a Caller,
    prefix: &'a str,
}

/// One change as its sender reads it.
struct Changed {
    what: String,
    from: Value,
    to: Value,
    undo: String,
}

impl Call<'_> {
    fn authority(&self) -> Authority {
        Authority::Chat(self.who.execution.clone())
    }
    async fn read(&self, method: &str, args: Value) -> Result<Value> {
        domain::invoke(
            self.store,
            Request::Read(self.authority(), method.into(), args),
        )
        .await
    }
    /// The write is keyed to the command's event, so a second run returns the first one's result.
    async fn write(&self, method: &str, mut body: Value) -> Result<Value> {
        body["request_id"] = json!(self.who.request());
        domain::save(self.store, self.authority(), method.into(), body).await
    }
    fn undo(&self, line: impl std::fmt::Display) -> String {
        format!("{}{line}", self.prefix)
    }
}

fn pretty(value: &Value) -> Result<String> {
    Ok(serde_json::to_string_pretty(value)?)
}

fn done(change: Changed, mut result: Value) -> Result<String> {
    let state = &result["effective_state"];
    let effective = if state["apply_mode"] == "restart" {
        "重启后生效"
    } else {
        "已立即生效"
    };
    let mut out = Map::new();
    out.insert(
        "change".into(),
        json!({"what":change.what,"from":change.from,"to":change.to,"effective":effective,"undo":change.undo}),
    );
    // A one-time code or a credential never belongs in a reply.
    if let Some(fields) = result.as_object_mut() {
        for secret in ["code", "token", "secret", "api_key"] {
            fields.remove(secret);
        }
    }
    out.insert("result".into(), result);
    pretty(&Value::Object(out))
}

fn need<'a>(value: &'a str, what: &str) -> Result<&'a str> {
    if value.is_empty() {
        Err(said(format!("缺少{what}。")))
    } else {
        Ok(value)
    }
}

/// A value typed in chat: JSON when it reads as such, otherwise its text.
fn typed(text: &str) -> Value {
    serde_json::from_str(text).unwrap_or_else(|_| json!(text))
}

pub(super) async fn status(store: &Store) -> String {
    let health = store.health().await;
    format!(
        "Yuki {} 运行中。\n数据库：{}；主 Agent：{}",
        crate::VERSION,
        if health.reader_ok && health.writer_accepting {
            "正常"
        } else {
            "异常"
        },
        if store.main.is_some() {
            "已配置"
        } else {
            "未配置"
        }
    )
}

/// What an irreversible command would do, before its sender confirms it.
pub(super) async fn impact(store: &Store, who: &Caller, found: &Found) -> Result<String> {
    let call = Call {
        store,
        who,
        prefix: super::ADMIN,
    };
    let (first, second) = word(&found.rest);
    let title = found.title();
    Ok(match title.as_str() {
        "person forget" => {
            if first.is_empty() {
                return Err(said("删除自己的全部数据请发 /ai forgetme。"));
            }
            if !who.admin {
                return Err(super::others());
            }
            let name = person_name(&call, first).await?;
            format!(
                "将删除“{name}”的人物资料、关联账号绑定、记忆、群成员关系和可归属的聊天记录，并停止任务及定时安排。不能撤回。"
            )
        }
        "person grant" => {
            let name = person_name(&call, need(first, " Person ID")?).await?;
            format!("“{name}”将成为超级管理员，可以查看和修改所有人的资料与全局设置。")
        }
        "person merge" => {
            let from = person_name(&call, need(first, " Person ID")?).await?;
            let to = person_name(&call, need(word(second).0, "目标 Person ID")?).await?;
            format!("“{from}”的账号、记忆和任务将并入“{to}”。合并后不能拆开。")
        }
        "binding transfer" => {
            let binding = call
                .read("binding.get", json!({"id":need(first, " Binding ID")?}))
                .await?;
            let to = person_name(&call, need(word(second).0, " Person ID")?).await?;
            format!(
                "{} 账号 {} 将转给“{to}”，之后的消息按“{to}”处理。",
                binding["platform"].as_str().unwrap_or(""),
                binding["external_account_id"].as_str().unwrap_or("")
            )
        }
        "presence transfer" => {
            let presence = call
                .read("presence.get", json!({"id":need(first, " Presence ID")?}))
                .await?;
            let to = person_name(&call, need(word(second).0, " Person ID")?).await?;
            format!(
                "{} 账号 {} 将不再代表 Yuki，改归“{to}”。",
                presence["platform"].as_str().unwrap_or(""),
                presence["external_account_id"].as_str().unwrap_or("")
            )
        }
        "model delete" => {
            let (_, document) = models(&call).await?;
            let id = need(first, "模型配置名")?;
            if document["profiles"].get(id).is_none() {
                return Err("not_found".into());
            }
            format!("将删除模型配置 {id}。仍被用途引用的配置不会删除。")
        }
        _ => return Err(unavailable()),
    })
}

/// Whether what a change left is still so. It is asked in the words of the domain the change was in.
pub(super) async fn unchanged(
    store: &Store,
    who: &Caller,
    reverse: &super::changes::Reverse,
) -> Result<()> {
    let Some((method, args, still)) = &reverse.still else {
        return Ok(());
    };
    let call = Call {
        store,
        who,
        prefix: super::ADMIN,
    };
    let now = call.read(method, args.clone()).await?;
    if still.iter().any(|(field, value)| now[*field] != *value) {
        return Err(said(
            "操作未完成：version_conflict。归属或状态已变化，没有覆盖。",
        ));
    }
    Ok(())
}

async fn person_name(call: &Call<'_>, id: &str) -> Result<String> {
    let person = call.read("person.get", json!({"id":id})).await?;
    Ok(person["display_name"]
        .as_str()
        .filter(|name| !name.is_empty())
        .unwrap_or(id)
        .to_owned())
}

pub(super) async fn run(
    store: &Store,
    who: &Caller,
    found: &Found,
    prefix: &str,
) -> Result<String> {
    let call = Call { store, who, prefix };
    if found.command.changes {
        let first = {
            let mut reader = store.readers().acquire().await?;
            domain::settled(&mut reader, &who.actor, &who.request()).await?
        };
        if let Some(mut result) = first {
            if let Some(fields) = result.as_object_mut() {
                fields.remove("code");
            }
            return pretty(&result);
        }
    }
    let (name, rest) = (found.command.name.as_str(), found.rest.as_str());
    match found.family.name.as_str() {
        "person" => person(&call, name, rest).await,
        "binding" => binding(&call, name, rest).await,
        "presence" => presence(&call, name, rest).await,
        "platform" => platform(&call, name, rest).await,
        "character" => character(&call, name, rest).await,
        "operation" => operation(&call, name, rest).await,
        "work" => work(&call, name, rest).await,
        "plugin" => plugin(&call, name, rest).await,
        "memory" => memory(&call, name, rest).await,
        "model" => model(&call, name, rest).await,
        "usage" => usage(&call, rest).await,
        "status" => match name {
            "" => Ok(status(store).await),
            _ => features(&call).await,
        },
        "secret" if name == "list" => secrets(&call).await,
        _ => Err(unavailable()),
    }
}

async fn person(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    let (first, after) = word(rest);
    match name {
        "list" => {
            return pretty(
                &call
                    .read("person.list", json!({"after":first,"limit":PAGE}))
                    .await?,
            );
        }
        "show" => {
            let id = if first.is_empty() {
                call.who.root.as_str()
            } else {
                first
            };
            return pretty(&call.read("person.get", json!({"id":id})).await?);
        }
        "create" => {
            let result = call
                .write(
                    "person.create",
                    json!({"expected_revision":0,"display_name":rest}),
                )
                .await?;
            let id = result["resource_id"].as_str().or(result["id"].as_str());
            let undo = id.map_or(String::new(), |id| {
                call.undo(format!("person disable {id}"))
            });
            return done(
                Changed {
                    what: "人物".into(),
                    from: Value::Null,
                    to: json!(rest),
                    undo,
                },
                result,
            );
        }
        _ => {}
    }
    let id = need(first, " Person ID")?;
    let before = call.read("person.get", json!({"id":id})).await?;
    let (method, body, field, to, undo) = match name {
        "rename" => {
            let to = need(after, "新名称")?;
            (
                "person.rename",
                json!({"id":id,"display_name":to}),
                "display_name",
                json!(to),
                call.undo(format!(
                    "person rename {id} {}",
                    before["display_name"].as_str().unwrap_or("")
                )),
            )
        }
        "enable" => (
            "person.enable",
            json!({"id":id,"expected_revision":before["source_revision"]}),
            "enabled",
            json!(true),
            call.undo(format!("person disable {id}")),
        ),
        "disable" => (
            "person.disable",
            json!({"id":id,"expected_revision":before["revision"]}),
            "enabled",
            json!(false),
            call.undo(format!("person enable {id}")),
        ),
        "grant" | "revoke" => {
            let grant = name == "grant";
            (
                if grant {
                    "person.superuser.grant"
                } else {
                    "person.superuser.revoke"
                },
                json!({"id":id,"expected_revision":before["revision"]}),
                "is_superuser",
                json!(grant),
                call.undo(format!(
                    "person {} {id}",
                    if grant { "revoke" } else { "grant" }
                )),
            )
        }
        "merge" => {
            let to = need(word(after).0, "目标 Person ID")?;
            (
                "person.merge",
                json!({"id":id,"to_person":to}),
                "id",
                json!(to),
                "不能撤回".into(),
            )
        }
        "forget" => (
            "person.forget",
            json!({"id":id}),
            "id",
            Value::Null,
            "不能撤回".into(),
        ),
        _ => return Err(unavailable()),
    };
    // A forgotten person's name is not repeated in the reply to their erasure.
    let from = before[field].clone();
    let result = call.write(method, body).await?;
    done(
        Changed {
            what: format!("人物 {id}"),
            from,
            to,
            undo,
        },
        result,
    )
}

async fn binding(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    let (first, after) = word(rest);
    if name == "list" {
        let mut args = json!({"limit":PAGE});
        match first {
            "all" => {
                if !call.who.admin {
                    return Err(super::others());
                }
            }
            "" => args["person_id"] = json!(call.who.root),
            person => args["person_id"] = json!(person),
        }
        if !after.is_empty() {
            args["after"] = json!(after);
        }
        return pretty(&call.read("binding.list", args).await?);
    }
    if name == "attach" {
        let person = need(first, " Person ID")?;
        let (platform, after) = word(after);
        let (account, label) = word(after);
        let before = call.read("person.get", json!({"id":person})).await?;
        let mut result = call
            .write(
                "binding.attach",
                json!({"id":person,"expected_revision":before["revision"],"platform":need(platform,"平台")?,
                    "external_account_id":need(account,"账号")?,"display_name":label}),
            )
            .await?;
        let undo = result["resource_id"].as_str().map_or(String::new(), |id| {
            call.undo(format!("binding unbind {id}"))
        });
        // Only a new binding advanced its owner's revision.
        let after = call.read("person.get", json!({"id":person})).await?;
        result["new"] = json!(after["revision"].as_i64() > before["revision"].as_i64());
        return done(
            Changed {
                what: format!("{platform} 账号 {account}"),
                from: Value::Null,
                to: json!(person),
                undo,
            },
            result,
        );
    }
    let id = need(first, " Binding ID")?;
    let before = call.read("binding.get", json!({"id":id})).await?;
    if name == "show" {
        return pretty(&before);
    }
    let mut body = json!({"id":id,"expected_revision":before["revision"]});
    let (method, from, to, undo) = match name {
        "enable" => (
            "binding.enable",
            before["status"].clone(),
            json!("active"),
            call.undo(format!("binding disable {id}")),
        ),
        "disable" => (
            "binding.disable",
            before["status"].clone(),
            json!("disabled"),
            call.undo(format!("binding enable {id}")),
        ),
        "unbind" => (
            "binding.unbind",
            before["status"].clone(),
            json!("ended"),
            call.undo("binding attach <Person ID> <平台> <账号>"),
        ),
        "transfer" => {
            let to = need(word(after).0, " Person ID")?;
            body = json!({"id":id,"to_person":to});
            (
                "binding.transfer",
                before["current_person_id"].clone(),
                json!(to),
                "不能撤回".into(),
            )
        }
        _ => return Err(unavailable()),
    };
    let result = call.write(method, body).await?;
    done(
        Changed {
            what: format!("账号绑定 {id}"),
            from,
            to,
            undo,
        },
        result,
    )
}

async fn presence(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    let (first, after) = word(rest);
    if name == "list" {
        return pretty(
            &call
                .read("presence.list", json!({"after":first,"limit":PAGE}))
                .await?,
        );
    }
    if name == "register" {
        let platform = need(first, "平台")?;
        let mut words = after.split_whitespace();
        let account = need(words.next().unwrap_or(""), "账号")?;
        let mut body = json!({"platform":platform,"external_account_id":account,"display_name":"","expected_revision":0});
        if let Some(assignment) = words.next() {
            body["expected_assignment_id"] = json!(assignment);
            body["expected_revision"] = json!(
                words
                    .next()
                    .and_then(|v| v.parse::<i64>().ok())
                    .ok_or_else(|| said("写了 Assignment ID 时还要写它的版本。"))?
            );
        }
        let result = call.write("presence.register", body).await?;
        let undo = result["resource_id"].as_str().map_or(String::new(), |id| {
            call.undo(format!("presence unregister {id}"))
        });
        return done(
            Changed {
                what: format!("{platform} 账号 {account}"),
                from: Value::Null,
                to: json!("Yuki"),
                undo,
            },
            result,
        );
    }
    let id = need(first, " Presence ID")?;
    let before = call.read("presence.get", json!({"id":id})).await?;
    if name == "show" {
        return pretty(&before);
    }
    let mut body = json!({"id":id,"expected_revision":before["revision"]});
    let (method, field, to, undo) = match name {
        "enable" | "disable" => {
            let on = name == "enable";
            body["enabled"] = json!(on);
            let back = if on { "disable" } else { "enable" };
            (
                "presence.state",
                "enabled",
                json!(on),
                call.undo(format!("presence {back} {id}")),
            )
        }
        "ingest-enable" | "ingest-disable" => {
            let on = name == "ingest-enable";
            body["ingest_eligible"] = json!(on);
            let back = if on {
                "ingest-disable"
            } else {
                "ingest-enable"
            };
            (
                "presence.state",
                "ingest_eligible",
                json!(on),
                call.undo(format!("presence {back} {id}")),
            )
        }
        "unregister" => (
            "presence.unregister",
            "status",
            json!("ended"),
            call.undo("presence register <平台> <账号>"),
        ),
        "transfer" => {
            let to = need(word(after).0, " Person ID")?;
            body["to_person"] = json!(to);
            (
                "presence.transfer",
                "status",
                json!(to),
                "不能撤回".to_owned(),
            )
        }
        _ => return Err(unavailable()),
    };
    let result = call.write(method, body).await?;
    done(
        Changed {
            what: format!("Yuki 账号 {id}"),
            from: before[field].clone(),
            to,
            undo,
        },
        result,
    )
}

async fn platform(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    let (first, after) = word(rest);
    let all = call.read("platform.list", json!({})).await?;
    if name == "list" {
        let brief: Map<String, Value> = all["platforms"]
            .as_object()
            .into_iter()
            .flatten()
            .map(|(id, row)| {
                (
                    id.clone(),
                    json!({"configured":row["configured"],"enabled":row["enabled"]}),
                )
            })
            .collect();
        return pretty(&Value::Object(brief));
    }
    let id = need(first, "平台")?;
    let before = all["platforms"].get(id).ok_or("not_found")?;
    if name == "show" {
        return pretty(before);
    }
    let was = before["enabled"] == true;
    let mut settings = before["settings"].clone();
    if let Some(fields) = settings.as_object_mut() {
        fields.remove("enabled");
    } else {
        settings = json!({});
    }
    let (enabled, what, from, to, undo) = match name {
        "enable" | "disable" => {
            let on = name == "enable";
            let back = if was { "enable" } else { "disable" };
            (
                on,
                format!("{id} enabled"),
                json!(was),
                json!(on),
                call.undo(format!("platform {back} {id}")),
            )
        }
        "set" => {
            let (key, value) = word(after);
            let key = need(key, "设置名")?;
            // Credentials have their own writer; a chat message stays in the ledger.
            if key.contains("secret") || key.contains("token") {
                return Err("secret_not_readable".into());
            }
            if settings.get(key).is_none() {
                return Err(said(format!("{id} 没有“{key}”这个设置。")));
            }
            let from = settings[key].clone();
            let to = if from.is_string() {
                json!(value)
            } else {
                typed(value)
            };
            settings[key] = to.clone();
            let undo = call.undo(format!(
                "platform set {id} {key} {}",
                from.as_str().map_or(from.to_string(), str::to_owned)
            ));
            (was, format!("{id} {key}"), from, to, undo)
        }
        _ => return Err(unavailable()),
    };
    let result = call
        .write(
            "platform.apply",
            json!({"expected_revision":all["revision"],"platform":id,"enabled":enabled,"settings":settings,"secrets":{}}),
        )
        .await?;
    done(
        Changed {
            what,
            from,
            to,
            undo,
        },
        result,
    )
}

async fn character(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    if name.starts_with("soul") {
        let before = call.read("character.soul.read", json!({})).await?;
        if name == "soul" {
            return Ok(before["content"].as_str().unwrap_or("").to_owned());
        }
        let result = call
            .write(
                "character.soul.save",
                json!({"expected_revision":before["revision"],"content":need(rest, "新全文")?}),
            )
            .await?;
        return done(
            Changed {
                what: "人格全文".into(),
                from: before["revision"].clone(),
                to: result["revision"].clone(),
                undo: call.undo("character soul set <原来的全文>"),
            },
            result,
        );
    }
    let before = call.read("character.get", json!({})).await?;
    let field = match name {
        "show" => return pretty(&before),
        "name" => "display_name",
        "bio" => "bio",
        _ => return Err(unavailable()),
    };
    let to = need(rest, "内容")?;
    let result = call
        .write(
            "character.update",
            json!({"expected_revision":before["revision"],(field):to}),
        )
        .await?;
    done(
        Changed {
            what: format!("角色 {name}"),
            undo: call.undo(format!(
                "character {name} {}",
                before[field].as_str().unwrap_or("")
            )),
            from: before[field].clone(),
            to: json!(to),
        },
        result,
    )
}

async fn operation(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    let id = need(word(rest).0, "操作 ID")?;
    let found = call.read("operation.get", json!({"request_id":id})).await?;
    if name == "show" {
        return pretty(&found);
    }
    // A management receipt records a result; there is no task behind it to run or stop.
    Err(said(
        "管理回执只记录原结果。请查原操作的状态，不能凭回执重放或取消。",
    ))
}

async fn work(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    let (first, after) = word(rest);
    if name == "list" {
        const STATES: [&str; 8] = [
            "queued",
            "running",
            "waiting_user",
            "waiting_external",
            "suspended",
            "completed",
            "failed",
            "cancelled",
        ];
        if !matches!(first, "" | "all") && !STATES.contains(&first) {
            let shown: String = first.chars().take(40).collect();
            return Err(said(format!("没有“{shown}”这个状态。")));
        }
        let mut args = json!({"after":after,"limit":PAGE});
        if !matches!(first, "" | "all") {
            args["state"] = json!(first);
        }
        if !call.who.admin {
            args["person_id"] = json!(call.who.root);
        }
        return pretty(&call.read("work.list", args).await?);
    }
    let id = need(first, "任务 ID")?;
    let before = call.read("work.get", json!({"id":id})).await?;
    if name == "show" {
        return pretty(&before);
    }
    let method = match name {
        "cancel" => "work.cancel",
        "resume" => "work.resume",
        _ => return Err(unavailable()),
    };
    let result = call
        .write(
            method,
            json!({"id":id,"expected_revision":before["revision"]}),
        )
        .await?;
    done(
        Changed {
            what: "任务".into(),
            from: before["state"].clone(),
            to: result["effective_state"]["status"].clone(),
            undo: if name == "cancel" {
                "不能撤回".into()
            } else {
                call.undo(format!("work cancel {id}"))
            },
        },
        result,
    )
}

async fn plugin(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    let (first, after) = word(rest);
    match name {
        "list" => return pretty(&call.read("plugin.list", json!({})).await?),
        "discover" => {
            let result = call
                .write("plugin.discover", json!({"expected_revision":0}))
                .await?;
            return pretty(&result);
        }
        "outbox" => return Err(unavailable()),
        "retry" => {
            let id = need(first, "通知分段编号")?;
            let before = call.read("plugin.outbox.get", json!({"id":id})).await?;
            let result = call
                .write(
                    "plugin.outbox.retry",
                    json!({"id":id,"expected_revision":before["revision"]}),
                )
                .await?;
            return done(
                Changed {
                    what: format!("通知分段 {id}"),
                    from: before["state"].clone(),
                    to: result["state"].clone(),
                    undo: "不能撤回".into(),
                },
                result,
            );
        }
        _ => {}
    }
    let id = need(first, "插件 ID")?;
    match name {
        "observe" => {
            let mut args = json!({"plugin_id":id});
            if !after.is_empty() {
                args["cursor"] = json!(after);
            }
            return pretty(&call.read("plugin.observe", args).await?);
        }
        "configuration" => {
            return pretty(
                &call
                    .read("plugin.configuration.read", json!({"plugin_id":id}))
                    .await?,
            );
        }
        "configure" => {
            let values: Value =
                serde_json::from_str(after).map_err(|_| said("插件配置要写成 JSON 对象。"))?;
            if !values.is_object() {
                return Err(said("插件配置要写成 JSON 对象。"));
            }
            let before = call
                .read("plugin.configuration.read", json!({"plugin_id":id}))
                .await?;
            let result = call
                .write(
                    "plugin.configuration.save",
                    json!({"plugin_id":id,"scope_type":"global","expected_revision":before["revision"],"values":values}),
                )
                .await?;
            return done(
                Changed {
                    what: format!("插件 {id} 配置"),
                    from: before["revision"].clone(),
                    to: result["revision"].clone(),
                    undo: call.undo(format!("plugin configure {id} <原来的 JSON>")),
                },
                result,
            );
        }
        _ => {}
    }
    let before = call.read("plugin.get", json!({"plugin_id":id})).await?;
    if name == "show" {
        return pretty(&before);
    }
    let mut body = json!({"plugin_id":id,"expected_revision":before["revision"]});
    let method = match name {
        "enable" => "plugin.enable",
        "disable" => "plugin.disable",
        "approve" => {
            let permissions: Vec<&str> = after.split_whitespace().collect();
            if permissions.is_empty() {
                return Err(said("要写出批准的权限，见 plugin show。"));
            }
            body["permissions"] = json!(permissions);
            "plugin.approve"
        }
        _ => return Err(unavailable()),
    };
    let result = call.write(method, body).await?;
    done(
        Changed {
            what: format!("插件 {id}"),
            from: before["status"].clone(),
            to: result["status"].clone(),
            undo: match name {
                "enable" => call.undo(format!("plugin disable {id}")),
                "disable" => call.undo(format!("plugin enable {id}")),
                _ => call.undo(format!("plugin approve {id} <原来的权限>")),
            },
        },
        result,
    )
}

async fn health_row(call: &Call<'_>, name: &str) -> Result<String> {
    let rows = call.read("health.read", json!({})).await?;
    let row = rows
        .as_array()
        .into_iter()
        .flatten()
        .find(|row| row["name"] == name)
        .ok_or_else(unavailable)?;
    pretty(row)
}

async fn memory(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    use crate::memory::{embedding, layers};
    match name {
        "doctor" => return health_row(call, "memory_consistency").await,
        "maintenance status" => return health_row(call, "memory_maintenance").await,
        "self-reflection status" if rest.is_empty() => {
            return health_row(call, "memory_self_reflection").await;
        }
        "dream list" => return health_row(call, "memory_dream_worker").await,
        "embedding status" | "embedding doctor" => {
            return pretty(&embedding::status(call.store).await?);
        }
        "embedding retry" => {
            if call.store.vectors.is_none() {
                return Err(unavailable());
            }
            return pretty(&embedding::retry_missing(call.store).await?);
        }
        // Both read what this conversation's own next turn is given.
        "resident status" if rest.is_empty() => {
            let command = layers::Resident::Render {
                entry: call.who.entry.clone(),
            };
            return pretty(&layers::resident(call.store, command).await?);
        }
        "episodes status" if rest.is_empty() => {
            let command = layers::Episodes::Show {
                entry: call.who.entry.clone(),
            };
            return pretty(&layers::episodes(call.store, command).await?);
        }
        _ => {}
    }
    let Some(action) = name.strip_prefix("profile ") else {
        return Err(unavailable());
    };
    let (first, after) = word(rest);
    let (person, rest) = if first == "user" {
        let (id, rest) = word(after);
        (need(id, " Person ID")?.to_owned(), rest)
    } else {
        (call.who.root.clone(), rest)
    };
    if person != call.who.root && !call.who.admin {
        return Err(super::others());
    }
    let (audience, rest) = word(rest);
    if !matches!(audience, "private" | "public") {
        return Err(said("要写明 private 或 public。"));
    }
    let version = |text: &str| -> Result<i64> {
        text.parse()
            .map_err(|_| said("版本必须是数字，见 memory profile history。"))
    };
    let base = json!({"person_id":person,"audience":audience});
    let mut args = base.clone();
    args["content"] = json!(true);
    match action {
        "show" => return pretty(&call.read("memory.profile.show", args).await?),
        "history" => {
            let mut found = call.read("memory.profile.history", args).await?;
            if !rest.is_empty() {
                let before = version(rest)?;
                if let Some(items) = found["versions"].as_array_mut() {
                    items.retain(|v| v["version"].as_i64().is_some_and(|v| v < before));
                }
            }
            return pretty(&found);
        }
        "diff" => {
            let (from, to) = word(rest);
            let mut args = base;
            args["from"] = json!(version(from)?);
            args["to"] = json!(version(to)?);
            return pretty(&call.read("memory.profile.diff", args).await?);
        }
        _ => {}
    }
    let before = call.read("memory.profile.show", args).await?;
    let mut body = base;
    let who = if person == call.who.root {
        String::new()
    } else {
        format!("user {person} ")
    };
    let (method, from, to, undo) = match action {
        "rollback" => {
            let to = version(rest)?;
            body["expected_version"] = before["version"].clone();
            body["version"] = json!(to);
            (
                "memory.profile.rollback",
                before["version"].clone(),
                json!(to),
                call.undo(format!(
                    "memory profile rollback {who}{audience} {}",
                    before["version"]
                )),
            )
        }
        "lock" | "unlock" => {
            let lock = action == "lock";
            let back = if before["locked"] == true {
                "lock"
            } else {
                "unlock"
            };
            (
                if lock {
                    "memory.profile.lock"
                } else {
                    "memory.profile.unlock"
                },
                before["locked"].clone(),
                json!(lock),
                call.undo(format!("memory profile {back} {who}{audience}")),
            )
        }
        _ => return Err(unavailable()),
    };
    let mut result = call.write(method, body).await?;
    result["was_locked"] = before["locked"].clone();
    done(
        Changed {
            what: format!("{audience} 画像"),
            from,
            to,
            undo,
        },
        result,
    )
}

/// The model file's revision and public document.
async fn models(call: &Call<'_>) -> Result<(Value, Value)> {
    let view = call.read("model.read", json!({})).await?;
    if view["valid"] != true {
        return Err("configuration_unavailable".into());
    }
    Ok((view["revision"].clone(), view["document"].clone()))
}

async fn model(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    let (first, after) = word(rest);
    match name {
        "stats" => return usage(call, rest).await,
        "test" | "discover" => {
            let id = need(first, "模型配置名")?;
            let method = format!("model.{name}");
            // Neither writes, so neither takes a request ID.
            let result = domain::save(
                call.store,
                call.authority(),
                method,
                json!({"profile_id":id}),
            )
            .await?;
            return pretty(&result);
        }
        _ => {}
    }
    let (revision, mut document) = models(call).await?;
    let known = |id: &str| -> Result<()> {
        if document["profiles"].get(id).is_none() {
            return Err(said(format!("没有模型配置“{id}”，见 model list。")));
        }
        Ok(())
    };
    let chat = document["routes"]["chat_agent"]
        .as_str()
        .unwrap_or("")
        .to_owned();
    // Everyone may see which model serves what; addresses and variable names are for administrators.
    let (what, from, to, undo) = match name {
        "show" => return pretty(&json!({"routes":document["routes"]})),
        "list" => {
            let profiles: Map<String, Value> = document["profiles"]
                .as_object()
                .into_iter()
                .flatten()
                .map(|(id, p)| {
                    (
                        id.clone(),
                        json!({"provider":p["provider"],"model":p["model"]}),
                    )
                })
                .collect();
            return pretty(&json!({"profiles":profiles,"routes":document["routes"]}));
        }
        "inspect" => {
            known(need(first, "模型配置名")?)?;
            return pretty(&document["profiles"][first]);
        }
        "use" => {
            known(need(first, "模型配置名")?)?;
            document["routes"]["chat_agent"] = json!(first);
            (
                "聊天模型".to_owned(),
                json!(chat),
                json!(first),
                call.undo(format!("model use {chat}")),
            )
        }
        "route" => {
            let id = need(word(after).0, "模型配置名")?;
            if !word(word(after).1).0.is_empty() {
                return Err(unavailable());
            }
            known(id)?;
            let task = need(first, "用途")?;
            let from = document["routes"][task].clone();
            if from.is_null() {
                return Err(said(format!("没有“{task}”这个用途，见 model show。")));
            }
            document["routes"][task] = json!(id);
            let undo = call.undo(format!(
                "model route {task} {}",
                from.as_str().unwrap_or("")
            ));
            (format!("用途 {task}"), from, json!(id), undo)
        }
        "effort" | "thinking" => {
            let (id, value) = if after.is_empty() {
                (chat.as_str(), first)
            } else {
                (first, after)
            };
            known(id)?;
            let (field, to) = match (name, value) {
                ("effort", value) => ("reasoning_effort", json!(need(value, "档位")?)),
                (_, "on") => ("thinking_enabled", json!(true)),
                (_, "off") => ("thinking_enabled", json!(false)),
                _ => return Err(said("要写 on 或 off。")),
            };
            let from = document["profiles"][id][field].clone();
            document["profiles"][id][field] = to.clone();
            let back = match &from {
                Value::Bool(on) => {
                    format!("model thinking {id} {}", if *on { "on" } else { "off" })
                }
                Value::String(level) => format!("model effort {id} {level}"),
                _ => format!("model unset {id} {field}"),
            };
            (format!("{id} {field}"), from, to, call.undo(back))
        }
        "edit" | "unset" => {
            known(need(first, "模型配置名")?)?;
            let (field, value) = word(after);
            let field = need(field, "参数")?;
            let profile = &mut document["profiles"][first];
            let from = profile[field].clone();
            let to = if name == "unset" {
                profile
                    .as_object_mut()
                    .ok_or("validation_error")?
                    .remove(field);
                Value::Null
            } else {
                let value = need(value, "值")?;
                let to = if from.is_string() {
                    json!(value)
                } else {
                    typed(value)
                };
                profile[field] = to.clone();
                to
            };
            let back = match &from {
                Value::Null => format!("model unset {first} {field}"),
                Value::String(text) => format!("model edit {first} {field} {text}"),
                other => format!("model edit {first} {field} {other}"),
            };
            (format!("{first} {field}"), from, to, call.undo(back))
        }
        "add" => {
            let (from, after) = word(after);
            let (model, extra) = word(after);
            if !extra.is_empty() {
                return Err(unavailable());
            }
            known(need(from, "已有配置名")?)?;
            let model = need(model, "模型 ID")?;
            if document["profiles"].get(first).is_some() {
                return Err(said(format!("已经有模型配置“{first}”。")));
            }
            let mut profile = document["profiles"][from].clone();
            profile["model"] = json!(model);
            document["profiles"][first] = profile;
            (
                format!("模型配置 {first}"),
                Value::Null,
                json!(model),
                call.undo(format!("model delete {first}")),
            )
        }
        "delete" => {
            known(need(first, "模型配置名")?)?;
            let used = document["routes"]
                .as_object()
                .into_iter()
                .flatten()
                .find(|(_, id)| **id == first)
                .map(|(task, _)| task.clone());
            if let Some(task) = used {
                return Err(said(format!("用途 {task} 还在用 {first}，先改用途。")));
            }
            let from = document["profiles"][first]["model"].clone();
            document["profiles"]
                .as_object_mut()
                .ok_or("validation_error")?
                .remove(first);
            (
                format!("模型配置 {first}"),
                from,
                Value::Null,
                "不能撤回".to_owned(),
            )
        }
        _ => return Err(unavailable()),
    };
    let result = call
        .write(
            "model.apply",
            json!({"expected_revision":revision,"document":document}),
        )
        .await?;
    done(
        Changed {
            what,
            from,
            to,
            undo,
        },
        result,
    )
}

async fn usage(call: &Call<'_>, rest: &str) -> Result<String> {
    let range = match word(rest).0 {
        "" => "today",
        range @ ("today" | "24h" | "7d" | "all") => range,
        // The usage ledger's shared contract has no 30-day window.
        "30d" => return Err(unavailable()),
        _ => return Err(said("时间范围是 today、24h、7d、30d 或 all。")),
    };
    let zone = call
        .store
        .main
        .as_ref()
        .and_then(|cfg| cfg.timezone.as_deref())
        .unwrap_or("UTC");
    pretty(
        &call
            .read(
                "model.stats",
                json!({"range":range,"timezone":zone,"group_by":"model"}),
            )
            .await?,
    )
}

async fn features(call: &Call<'_>) -> Result<String> {
    let rows = call.read("health.read", json!({})).await?;
    let lines: Vec<String> = rows
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(|row| {
            let name = row["name"].as_str()?;
            let state = match (row["enabled"].as_bool(), row["running"].as_bool()) {
                (Some(false), _) => "未开启",
                (_, Some(true)) => "运行中",
                (Some(true), Some(false)) => "未运行",
                (Some(true), None) => "已开启",
                _ => return None,
            };
            Some(format!("{name}：{state}"))
        })
        .collect();
    Ok(lines.join("\n"))
}

/// The names of the sender's own command secrets, never a value.
async fn secrets(call: &Call<'_>) -> Result<String> {
    let path = call.store.command_secrets.clone().ok_or_else(unavailable)?;
    let root = call.who.root.clone();
    let names =
        tokio::task::spawn_blocking(move || crate::privacy::secrets::names(&path, &root)).await??;
    if names.is_empty() {
        return Ok("没有保存的命令密钥。".into());
    }
    Ok(names.join("\n"))
}
