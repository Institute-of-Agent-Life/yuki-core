//! Commands of the shared management domain, and reads that need no writer.
use super::{Caller, Found, Impact, Preview, catalog::word, said, unavailable};
use crate::{
    Result,
    operator::{
        config::{self, Authority},
        domain::{self, Request, Seen},
    },
    store::Store,
};
use serde_json::{Map, Value, json};

const PAGE: i64 = 20;

pub(super) struct Call<'a> {
    pub store: &'a Store,
    pub who: &'a Caller,
    prefix: &'a str,
    /// What the write compares before it writes: a confirmed preview, or what an undone change left.
    seen: Vec<Seen>,
}

/// What a command answers, and what going back over its change needs beyond that.
pub(super) struct Answer {
    pub text: String,
    /// The edits of the model file, when `undo` can take them back.
    pub detail: Value,
}
impl Answer {
    pub fn said(text: impl Into<String>) -> Self {
        Self {
            text: text.into(),
            detail: Value::Null,
        }
    }
    pub fn shown(value: &Value) -> Result<Self> {
        Ok(Self::said(pretty(value)?))
    }
}

/// One change as its sender reads it.
struct Changed {
    what: String,
    from: Value,
    to: Value,
    undo: String,
}

impl Call<'_> {
    pub fn authority(&self) -> Authority {
        self.who.authority()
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
        let seen = self.seen.clone();
        domain::save_held(self.store, self.authority(), method.into(), body, seen).await
    }
    /// A confirmed write names what its sender was shown, or it is shown to them first.
    fn reviewed(&self) -> Result<()> {
        if self.seen.is_empty() {
            return Err("version_conflict".into());
        }
        Ok(())
    }
    /// Whoever asked may still ask. Read right before something leaves the Host, and before what came of it
    /// is told.
    pub async fn may(&self, capability: &str) -> Result<()> {
        let mut reader = self.store.readers().begin().await?;
        config::authorize(&mut reader, None, &self.authority(), capability).await?;
        Ok(())
    }
    pub fn undo(&self, line: impl std::fmt::Display) -> String {
        format!("{}{line}", self.prefix)
    }
}

pub(super) fn pretty(value: &Value) -> Result<String> {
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

pub(super) fn need<'a>(value: &'a str, what: &str) -> Result<&'a str> {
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
        "Yuki 版本 {} 运行中。\n数据库：{}；主 Agent：{}",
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

/// What an irreversible command would do, and what that was read from.
pub(super) async fn impact(store: &Store, who: &Caller, found: &Found) -> Result<Impact> {
    let call = Call {
        store,
        who,
        prefix: super::ADMIN,
        seen: Vec::new(),
    };
    let (first, second) = word(&found.rest);
    let title = found.title();
    let mut preview = Preview::default();
    let mut line = None;
    let affects = match title.as_str() {
        "model delete" => {
            // A second preview is of the same configuration, at the revision it has now.
            let (affects, reviewed) = super::models::delete_impact(&call, first).await?;
            line = Some(reviewed);
            affects
        }
        "environment restore" => super::ops::restore_impact(&call, &found.rest).await?,
        "person forget" => {
            if first.is_empty() {
                return Err(said("删除自己的全部数据请发 /ai forgetme。"));
            }
            if !who.admin {
                return Err(super::others());
            }
            let name = shown_person(&call, first, &mut preview).await?;
            format!(
                "将删除“{name}”的人物资料、关联账号绑定、记忆、群成员关系和可归属的聊天记录，并停止任务及定时安排。不能撤回。"
            )
        }
        "person grant" => {
            let name = shown_person(&call, need(first, " Person ID")?, &mut preview).await?;
            format!("“{name}”将成为超级管理员，可以查看和修改所有人的资料与全局设置。")
        }
        "person merge" => {
            let from = shown_person(&call, need(first, " Person ID")?, &mut preview).await?;
            let to = need(word(second).0, "目标 Person ID")?;
            let to = shown_person(&call, to, &mut preview).await?;
            format!("“{from}”的账号、记忆和任务将并入“{to}”。合并后不能拆开。")
        }
        "binding transfer" => {
            let args = json!({"id":need(first, " Binding ID")?});
            let binding = call.read("binding.get", args.clone()).await?;
            preview.domain.push(Seen::of(
                "binding.get",
                args,
                &binding,
                &["current_person_id", "status", "revision"],
            ));
            let to = need(word(second).0, " Person ID")?;
            let to = shown_person(&call, to, &mut preview).await?;
            format!(
                "{} 账号 {} 将转给“{to}”，之后的消息按“{to}”处理。",
                binding["platform"].as_str().unwrap_or(""),
                binding["external_account_id"].as_str().unwrap_or("")
            )
        }
        "presence transfer" => {
            let args = json!({"id":need(first, " Presence ID")?});
            let presence = call.read("presence.get", args.clone()).await?;
            preview.domain.push(Seen::of(
                "presence.get",
                args,
                &presence,
                &["status", "revision"],
            ));
            let to = need(word(second).0, " Person ID")?;
            let to = shown_person(&call, to, &mut preview).await?;
            format!(
                "{} 账号 {} 将不再代表 Yuki，改归“{to}”。",
                presence["platform"].as_str().unwrap_or(""),
                presence["external_account_id"].as_str().unwrap_or("")
            )
        }
        _ if found.family.name == "skill" => super::skills::impact(store, who, found).await?,
        _ => return Err(unavailable()),
    };
    Ok(Impact {
        affects,
        line,
        preview,
    })
}

/// The name a preview shows for a person. Who that is, with everybody merged into them, goes with it.
async fn shown_person(call: &Call<'_>, id: &str, preview: &mut Preview) -> Result<String> {
    let args = json!({"id":id});
    let family = call.read("person.family", args.clone()).await?;
    preview
        .domain
        .push(Seen::of("person.family", args, &family, &["id", "members"]));
    person_name(call, id).await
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
    seen: Vec<Seen>,
) -> Result<Answer> {
    let call = Call {
        store,
        who,
        prefix,
        seen,
    };
    if found.command.changes {
        let first = {
            let mut reader = store.readers().acquire().await?;
            domain::settled(&mut reader, &who.actor, &who.request()).await?
        };
        if let Some(mut result) = first {
            // A model file's save keeps its whole answer, with the change to put on record.
            if found.family.name == "model"
                && let Some(answer) = super::models::resumed(&call).await?
            {
                return Ok(answer);
            }
            if let Some(fields) = result.as_object_mut() {
                fields.remove("code");
            }
            return Answer::shown(&result);
        }
    }
    let (name, rest) = (found.command.name.as_str(), found.rest.as_str());
    if found.family.name == "model" && name != "stats" {
        let answer = super::models::run(&call, name, rest).await;
        return answer.map_err(|error| match error.downcast_ref::<super::Said>() {
            // What does not fit a command is answered with the usage of just that command.
            Some(said) if said.1 == "usage" && !said.0.contains("用法") => {
                let line = super::catalog::usage(prefix, found.family, found.command);
                super::coded("usage", format!("{}\n{line}", said.0))
            }
            _ => error,
        });
    }
    let text = match found.family.name.as_str() {
        "person" => person(&call, name, rest).await,
        "binding" => binding(&call, name, rest).await,
        "presence" => presence(&call, name, rest).await,
        "platform" => platform(&call, name, rest).await,
        "character" => character(&call, name, rest).await,
        "operation" => operation(&call, name, rest).await,
        "work" => work(&call, name, rest).await,
        "plugin" => plugin(&call, name, rest).await,
        "sticker" => super::sticker::run(&call, name, rest).await,
        "memory" => memory(&call, name, rest).await,
        "environment" => super::ops::environment(&call, name, rest).await,
        "logs" => super::ops::logs(&call, rest).await,
        "model" | "usage" => usage(&call, rest).await,
        "status" => match name {
            "" => Ok(status(store).await),
            _ => features(&call).await,
        },
        "secret" => super::secrets::run(store, who, name, rest).await,
        _ => Err(unavailable()),
    };
    text.map(Answer::said)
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
            if grant {
                call.reviewed()?;
            }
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
            call.reviewed()?;
            let to = need(word(after).0, "目标 Person ID")?;
            (
                "person.merge",
                json!({"id":id,"to_person":to}),
                "id",
                json!(to),
                "不能撤回".into(),
            )
        }
        "forget" => {
            call.reviewed()?;
            (
                "person.forget",
                json!({"id":id}),
                "id",
                Value::Null,
                "不能撤回".into(),
            )
        }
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
        let result = call
            .write(
                "binding.attach",
                json!({"id":person,"expected_revision":before["revision"],"platform":need(platform,"平台")?,
                    "external_account_id":need(account,"账号")?,"display_name":label}),
            )
            .await?;
        let undo = result["resource_id"].as_str().map_or(String::new(), |id| {
            call.undo(format!("binding unbind {id}"))
        });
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
            call.reviewed()?;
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
            call.reviewed()?;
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
        let mut brief = Map::new();
        for (id, platform) in crate::gateway::health::platforms(call.store).await? {
            let mut row = platform.summary();
            row["connected"] = json!(platform.connected);
            brief.insert(id, row);
        }
        return pretty(&json!({"platforms":brief}));
    }
    let id = need(first, "平台")?;
    let before = all["platforms"].get(id).ok_or("not_found")?;
    if name == "show" {
        let shown = ["enabled", "settings", "configured", "apply_mode"]
            .into_iter()
            .filter_map(|field| Some((field.to_owned(), before.get(field)?.clone())))
            .collect();
        return pretty(&Value::Object(shown));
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
        "outbox" => return super::ops::outbox(call, rest).await,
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

/// A repeat of the paid one in the same message is the first, and gets its answer.
pub(super) fn vectors_request(who: &Caller, task: &crate::memory::embedding::Task) -> String {
    match task {
        crate::memory::embedding::Task::Rebuild => who.once("memory embedding rebuild"),
        _ => who.request(),
    }
}

async fn vectors(call: &Call<'_>, task: crate::memory::embedding::Task) -> Result<Value> {
    let request = vectors_request(call.who, &task);
    crate::memory::embedding::manage(call.store, call.authority(), request, task).await
}

/// Ask the embedding service for one vector now. It is on record before it leaves, so the message that
/// asked never pays twice; what is stored and queued is `embedding status`.
async fn doctor(call: &Call<'_>) -> Result<String> {
    const COST: &str = "这是一次真实请求，可能产生费用。";
    let earlier = super::attempted(call.store, call.who, "memory embedding doctor", None).await?;
    let result = if earlier["new"] == true {
        call.may("control.memory.rebuild").await?;
        let result = crate::memory::embedding::doctor(call.store).await?;
        let kept = Some(result.clone());
        super::attempted(call.store, call.who, "memory embedding doctor", kept).await?;
        call.may("control.memory.rebuild").await?;
        result
    } else if earlier["result"].is_object() {
        earlier["result"].clone()
    } else {
        return Err(said(
            "这条消息的试连已经发出过，结果未知，没有再发。要再试请另发一条消息。",
        ));
    };
    if result["ok"] == true {
        return Ok(format!(
            "Embedding Provider 检查通过：{} 维 dense vector。{COST}",
            result["dimensions"]
        ));
    }
    Err(said(format!(
        "Embedding Provider 检查失败：{}。{COST}",
        super::models::failure(result["error_category"].as_str().unwrap_or_default())
    )))
}

async fn memory(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    use crate::memory::{embedding, layers};
    match name {
        "doctor" => return health_row(call, "memory_consistency").await,
        "maintenance status" => return health_row(call, "memory_maintenance").await,
        "self-reflection status" if rest.is_empty() => {
            return health_row(call, "memory_self_reflection").await;
        }
        "dream list" => {
            let mut row: Value =
                serde_json::from_str(&health_row(call, "memory_dream_worker").await?)?;
            let mut reader = call.store.readers().acquire().await?;
            row["runs"] = crate::memory::upkeep::manual::list(&mut reader, "dream").await?;
            return pretty(&row);
        }
        "embedding status" => return pretty(&embedding::status(call.store).await?),
        "embedding doctor" | "embedding retry" | "embedding rebuild" | "embedding purge-old"
            if call.store.vectors.is_none() =>
        {
            return Err(unavailable());
        }
        "embedding doctor" => return doctor(call).await,
        "embedding retry" => {
            return pretty(&vectors(call, embedding::Task::Retry).await?);
        }
        "embedding rebuild" => {
            let done = vectors(call, embedding::Task::Rebuild).await?;
            return Ok(format!(
                "已为当前 Profile 重新排队 {} 条 active facts。",
                done["queued"]
            ));
        }
        "embedding purge-old" => {
            let done = vectors(call, embedding::Task::Purge).await?;
            return Ok(format!(
                "已清理 {} 个非当前 Embedding Profile。",
                done["purged"]
            ));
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
    let mut lines: Vec<String> = rows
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
    lines.push(format!(
        "画图：{}",
        super::models::drawing(call.store).await?
    ));
    Ok(lines.join("\n"))
}
