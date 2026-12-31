//! Management commands sent as chat messages.
//!
//! Admission claims the original event and records it here in one transaction. A worker then runs the
//! command under the sender's own authority, which every write checks again, and stores the reply
//! with the command's end. A command that changes the store directly does both in one transaction;
//! one that goes through the management domain keys its request to the event, so a restart between
//! the two reads the first result back.
mod catalog;
mod changes;
pub(crate) mod local;
pub(crate) mod model;
mod models;
mod night;
mod ops;
mod preferences;
mod run;
pub(crate) mod secrets;
pub(crate) mod settings;
mod skills;
mod sticker;
#[cfg(test)]
pub(crate) mod tests;
pub(crate) mod wishes;

use crate::{
    Result,
    ingress::admit::{self, Frame, Segment},
    operator::{config::Authority, domain::Seen},
    runtime::effects,
    store::{Mutation, Store},
};
use catalog::{Found, Who, word};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sqlx::{Row, SqliteConnection};
use std::time::Duration;

const NO_MESSAGE: i64 = i64::MAX;

type Failure = Box<dyn std::error::Error + Send + Sync>;

const ADMIN: &str = "/ai admin ";
const PAGE: i64 = 20;
const SELF: &str = "/ai ";
pub(crate) const GROUP_SESSION: &str = "权限不足：群聊新会话和公共历史压缩仅限超级管理员。";

pub enum Change {
    /// A command whose whole effect is in this store.
    Perform(i64),
    /// The answer to a command that ran outside this store, and what it was when it changed something.
    Settle(i64, String, Option<Ran>),
    /// The preview of an irreversible command that now waits for confirmation, and its text.
    Ask(i64, String, Impact),
    /// Something about to be done once for a request outside this store, or what came of it: a model's
    /// trial, or a change of the private credentials.
    Trial {
        source: String,
        profile: String,
        result: Option<serde_json::Value>,
    },
    /// A deleted secret: the command's title and the ids of the saves it means. Their files are cleaned after.
    DeleteSecret(i64, String, crate::privacy::secrets::Saves),
    /// What an irreversible skill command showed, kept until its sender confirms it.
    Review(Box<skills::Review>),
    /// What a turn that ended was asked to do with its session, or why that failed just now.
    Session(i64, Option<String>),
    /// Its sender may no longer be answered.
    Abandon(i64),
}

/// A command that ran, with its own answer.
pub struct Ran {
    found: Found,
    answer: String,
    /// What `undo` needs beyond the answer.
    detail: serde_json::Value,
}

/// What an irreversible command would do, before its sender confirms it.
pub struct Impact {
    affects: String,
    /// What runs once it is confirmed, when that is not the message itself.
    line: Option<String>,
    preview: Preview,
}

/// What a preview was made from. The confirmed command compares it where it writes.
#[derive(Clone, Default, Serialize, Deserialize)]
#[serde(default)]
struct Preview {
    #[serde(skip_serializing_if = "Vec::is_empty")]
    domain: Vec<Seen>,
}

/// The sender of a command, as the store knows them now.
struct Caller {
    /// The message that asked. `NO_MESSAGE` for a schedule, which comes after every message.
    event: i64,
    /// The tool call, when Yuki runs the command for the sender of an ordinary message.
    call: Option<String>,
    execution: String,
    actor: String,
    root: String,
    admin: bool,
    private: bool,
    entry: String,
    confirmed: bool,
    /// What the preview they confirmed was made from.
    seen: Preview,
}
impl Caller {
    fn authority(&self) -> Authority {
        match &self.call {
            None => Authority::Chat(self.execution.clone()),
            Some(call) => Authority::Tool {
                execution: self.execution.clone(),
                operation: call.clone(),
            },
        }
    }
    /// One stable request ID for each command, so a repeated run is the same request.
    fn request(&self) -> String {
        Self::stable(&match &self.call {
            None => json!(["chat-command", self.event]),
            Some(call) => json!(["chat-command", self.execution, call]),
        })
    }
    /// The ID of something one message asks for once, however many calls its turn makes of it.
    fn once(&self, what: &str) -> String {
        if self.event == NO_MESSAGE {
            return self.request();
        }
        Self::stable(&json!(["chat-message", self.event, what]))
    }
    fn stable(asked: &serde_json::Value) -> String {
        let hash = crate::memory::scope::hash(asked);
        format!(
            "{}-{}-4{}-8{}-{}",
            &hash[..8],
            &hash[8..12],
            &hash[13..16],
            &hash[17..20],
            &hash[20..32]
        )
    }
    /// The same request as the store's own records name it.
    fn source(&self) -> String {
        match &self.call {
            None => self.event.to_string(),
            Some(call) => format!("{}:{call}", self.execution),
        }
    }
}

fn text(frame: &Frame) -> String {
    frame.text.clone().unwrap_or_else(|| {
        frame
            .segments
            .iter()
            .filter_map(|s| match s {
                Segment::Text { text } => Some(text.as_str()),
                _ => None,
            })
            .collect()
    })
}

/// What `/ai …` names, or None when the message is no command.
pub(crate) fn command(text: &str) -> Option<&str> {
    // Upstream: `lower == "/ai" or lower.startswith("/ai ")`. No other blank follows the word.
    let (ai, rest) = text.trim().split_at_checked("/ai".len())?;
    (ai.eq_ignore_ascii_case("/ai") && (rest.is_empty() || rest.starts_with(' ')))
        .then(|| rest.trim())
}

pub(crate) fn starts(line: &str, words: &[&str]) -> bool {
    let mut given = line.split_whitespace();
    words
        .iter()
        .all(|w| given.next().is_some_and(|g| g.eq_ignore_ascii_case(w)))
}

pub(crate) enum Session {
    New,
    Compact(String),
}

/// The session commands Main runs in the order of the conversation.
pub(crate) fn session(text: &str) -> Option<Session> {
    let line = command(text)?;
    let line = if starts(line, &["admin", "session"]) {
        word(word(line).1).1
    } else {
        line
    };
    let (name, rest) = word(line);
    if name.eq_ignore_ascii_case("compact") {
        return Some(Session::Compact(rest.to_owned()));
    }
    (name.eq_ignore_ascii_case("new") && rest.is_empty()).then_some(Session::New)
}

/// Whether the message is a command, whoever runs it.
pub(crate) async fn typed(conn: &mut SqliteConnection, frame: &Frame) -> Result<bool> {
    let words = crate::ingress::reading::words(conn, frame).await?;
    Ok(command(&words).is_some_and(known))
}

/// Whether what follows `/ai` names a command, as upstream reads it: by its first word. Anything else is
/// said to Yuki, not to this Host.
pub(crate) fn known(line: &str) -> bool {
    let first = word(line).0;
    first.is_empty()
        || OWN
            .iter()
            .chain(&UNAVAILABLE)
            .chain(&NAMES)
            .any(|name| first.eq_ignore_ascii_case(name))
        || switch(line)
}

/// The switch of the group it is said in, which that group's gateway answers. It comes here from a message
/// that is in no such group.
fn switch(line: &str) -> bool {
    crate::ingress::reading::switch(&format!("/ai {line}")).is_some()
}

/// Store the answer to a claimed command. The gateway worker of the memory commands sends it.
pub(crate) async fn reply(
    conn: &mut SqliteConnection,
    event: i64,
    execution: &str,
    actor: &str,
    text: &str,
) -> Result<()> {
    effects::apply(
        conn,
        &effects::Action::Intent {
            execution: execution.into(),
            actor: actor.into(),
            id: format!("memory-reply:{event}"),
            action: effects::Operation::External,
            target: "send".into(),
            payload: json!({"text":text}).to_string(),
            parent: None,
            ordinal: None,
        },
    )
    .await?;
    sqlx::query("INSERT INTO memory_command_events(event,execution) VALUES(?,?) ON CONFLICT(event) DO NOTHING")
        .bind(event)
        .bind(execution)
        .execute(conn)
        .await?;
    Ok(())
}

/// Whether an earlier stop of the conversation has not been carried out yet. What came after it waits, session
/// commands too, and goes on when the stop is done, refused or failed.
pub(crate) async fn stopping(conn: &mut SqliteConnection, entry: &str, event: i64) -> Result<bool> {
    Ok(
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM stops_waiting WHERE entry=? AND event<?)")
            .bind(entry)
            .bind(event)
            .fetch_one(conn)
            .await?,
    )
}

/// Whether a later stop has been carried out, or a later session begun: the message starts nothing any more.
pub(crate) async fn over(conn: &mut SqliteConnection, entry: &str, event: i64) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM chat_commands c JOIN events e ON e.id=c.event
          WHERE e.entry_id=?1 AND c.event>?2 AND c.stop='done')
         OR EXISTS(SELECT 1 FROM session_starts s JOIN events e ON e.id=s.event WHERE e.entry_id=?1 AND s.event>?2)",
    )
    .bind(entry)
    .bind(event)
    .fetch_one(conn)
    .await?)
}

/// Whether the line is a stop of the conversation.
fn stop(line: &str) -> bool {
    starts(line, &["stop"])
        || starts(line, &["admin", "session", "stop"]) && line.split_whitespace().count() == 3
}

async fn claim(conn: &mut SqliteConnection, event: i64, confirms: Option<i64>) -> Result<()> {
    let proof = admit::claim(conn, event).await?;
    let execution = proof["execution"]
        .as_str()
        .ok_or("missing command execution")?;
    sqlx::query(
        "INSERT INTO chat_commands(event,execution,state,confirms) VALUES(?,?,'pending',?)",
    )
    .bind(event)
    .bind(execution)
    .bind(confirms)
    .execute(&mut *conn)
    .await?;
    sqlx::query("INSERT INTO memory_command_events(event,execution) VALUES(?,?)")
        .bind(event)
        .bind(execution)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
        .bind(execution)
        .execute(conn)
        .await?;
    Ok(())
}

/// "确认 N" for command N, which waits for one. Only its own sender confirms it, in the same conversation.
pub(crate) async fn confirm(conn: &mut SqliteConnection, event: i64, number: i64) -> Result<()> {
    let own: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM chat_commands c JOIN events old ON old.id=c.event JOIN events e ON e.id=?1
          JOIN persons p ON p.id=old.raw_actor JOIN persons q ON q.id=e.raw_actor AND q.enabled
         WHERE c.event=?2 AND c.state='asked' AND c.event<?1 AND old.entry_id=e.entry_id
          AND coalesce(p.current_root,p.id)=coalesce(q.current_root,q.id)
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=c.event))",
    )
    .bind(event)
    .bind(number)
    .fetch_one(&mut *conn)
    .await?;
    if !own {
        let proof = admit::claim(conn, event).await?;
        let execution = proof["execution"]
            .as_str()
            .ok_or("missing command execution")?;
        let actor = proof["original_actor"]
            .as_str()
            .ok_or("missing original actor")?;
        reply(conn, event, execution, actor, "没有等你确认的这一项。").await?;
        sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
            .bind(execution)
            .execute(conn)
            .await?;
        return Ok(());
    }
    sqlx::query("UPDATE chat_commands SET state='done' WHERE event=?")
        .bind(number)
        .execute(&mut *conn)
        .await?;
    claim(conn, event, Some(number)).await
}

/// Record a command `/ai …` for the worker that runs it.
pub(crate) async fn route(conn: &mut SqliteConnection, event: i64, text: &str) -> Result<()> {
    let line = command(text).ok_or("state_mismatch")?;
    claim(conn, event, None).await?;
    if stop(line) {
        sqlx::query("UPDATE chat_commands SET stop='asked' WHERE event=?")
            .bind(event)
            .execute(&mut *conn)
            .await?;
    }
    if line.is_empty() || line.eq_ignore_ascii_case("help") {
        // History and window reads leave a control out by this row.
        let entry: String = sqlx::query_scalar("SELECT entry_id FROM events WHERE id=?")
            .bind(event)
            .fetch_one(&mut *conn)
            .await?;
        let generation = crate::runtime::main::window(conn, &entry).await?;
        sqlx::query("INSERT INTO main_controls(event,command,generation) VALUES(?,'/ai help',?)")
            .bind(event)
            .bind(generation)
            .execute(conn)
            .await?;
    }
    Ok(())
}

async fn caller(conn: &mut SqliteConnection, event: i64) -> Result<(Caller, String)> {
    let row = sqlx::query(
        "SELECT coalesce(c.confirms,c.event) AS asked,c.execution,c.confirms,e.raw_actor,e.entry_id,d.scope,r.id AS root,r.admin,
          (SELECT line FROM chat_commands WHERE event=c.confirms) AS line,
          (SELECT seen FROM chat_commands WHERE event=c.confirms) AS seen,
          (SELECT envelope FROM events WHERE id=coalesce(c.confirms,c.event)) AS envelope
         FROM chat_commands c JOIN events e ON e.id=c.event JOIN entries d ON d.id=e.entry_id
         JOIN persons p ON p.id=e.raw_actor AND p.enabled
         JOIN persons r ON r.id=coalesce(p.current_root,p.id) AND r.enabled
         WHERE c.event=? AND c.state='pending'",
    )
    .bind(event)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or("unauthenticated")?;
    // What was shown is what runs, whoever wrote the command: the sender or Yuki for them.
    let shown = match row.try_get::<Option<String>, _>("line")? {
        Some(line) => Some(line),
        None => skills::reviewed(conn, event).await?,
    };
    let line = match shown {
        Some(line) => line,
        None => {
            let frame: Frame = serde_json::from_str(row.try_get("envelope")?)?;
            command(&crate::ingress::reading::text(conn, row.try_get("asked")?, &frame).await?)
                .ok_or("state_mismatch")?
                .to_owned()
        }
    };
    let seen: Option<&str> = row.try_get("seen")?;
    Ok((
        Caller {
            event,
            call: None,
            execution: row.try_get("execution")?,
            actor: row.try_get("raw_actor")?,
            root: row.try_get("root")?,
            admin: row.try_get("admin")?,
            private: row.try_get::<&str, _>("scope")? == "private",
            entry: row.try_get("entry_id")?,
            confirmed: row.try_get::<Option<i64>, _>("confirms")?.is_some(),
            seen: seen
                .map(serde_json::from_str)
                .transpose()?
                .unwrap_or_default(),
        },
        line,
    ))
}

/// What a line comes to for this sender.
enum Plan {
    Say(String),
    Ask(Found),
    Run(Found, &'static str),
    /// A command outside the management catalogue: `/ai ping`, `/ai link`.
    Own(&'static str, String),
}

const OWN: [&str; 6] = ["ping", "status", "whoami", "stop", "link", "secret"];
/// Self commands of Yuki 4.2.1 that this Host has no store for.
const UNAVAILABLE: [&str; 1] = ["plugin"];
/// The other first words upstream reads as a command.
const NAMES: [&str; 9] = [
    "help",
    "new",
    "compact",
    "forgetme",
    "memory",
    "preference",
    "automation",
    "admin",
    "confirm",
];
const SELF_HELP: &str = "Yuki 命令：
/ai help | ping | status | whoami
/ai new | compact [重点] | stop（当前会话；群内 new/compact 需要管理员资格）
/ai link（私聊配对本人客户端）
/ai forgetme（另发一条消息确认后删除本人数据）
/ai memory list|add|update|delete|evidence|show|explain|history|conflicts|correct|invalidate|restore
/ai automation list|completed|show|pause|resume|cancel|run|history
/ai preference list|set|delete
/ai secret set|list|delete|cancel（限私聊）
/ai admin help（查看状态、配置和用量；修改全局设置要管理员资格）";
/// What `/ai memory` takes; the rest of the family is under `/ai admin memory`.
const OWN_MEMORY: [&str; 9] = [
    "list",
    "explain",
    "history",
    "conflicts",
    "profile show",
    "profile history",
    "profile diff",
    "resident status",
    "episodes status",
];

fn plan(line: &str, who: &Caller) -> Plan {
    let (first, rest) = word(line);
    if who.call.is_none() && switch(line) {
        return Plan::Say("群开关只能在要开关的群里单独发送：/ai on 或 /ai off。".into());
    }
    if first.is_empty() || first.eq_ignore_ascii_case("help") {
        return Plan::Say(if rest.is_empty() {
            SELF_HELP.into()
        } else {
            catalog::help(ADMIN, rest)
        });
    }
    if first.eq_ignore_ascii_case("admin") {
        let (name, about) = word(rest);
        if name.is_empty() || name.eq_ignore_ascii_case("help") {
            return Plan::Say(catalog::help(ADMIN, about));
        }
        if name.eq_ignore_ascii_case("search") {
            return Plan::Say(find(about));
        }
        if name.eq_ignore_ascii_case("manual") {
            return Plan::Say(ops::manual(about).unwrap_or_else(|e| refusal(e.as_ref())));
        }
        if starts(rest, &["session", "stop"]) {
            return match catalog::parse(rest) {
                Ok(found) if !found.rest.is_empty() => {
                    Plan::Say(catalog::usage(ADMIN, found.family, found.command))
                }
                Ok(_) => Plan::Own("stop", String::new()),
                Err(text) => Plan::Say(text),
            };
        }
        return managed(rest, who, ADMIN);
    }
    if starts(line, &["automation", "archive"]) {
        let page = word(rest).1;
        return managed(&format!("automation completed {page}"), who, "/ai ");
    }
    if first.eq_ignore_ascii_case("preference") {
        return managed(line, who, SELF);
    }
    if first.eq_ignore_ascii_case("memory") || first.eq_ignore_ascii_case("automation") {
        return match catalog::parse(line) {
            Err(text) => Plan::Say(text),
            Ok(found)
                if found.family.name == "memory"
                    && !OWN_MEMORY.contains(&found.command.name.as_str())
                    && !found.command.name.starts_with("profile ") =>
            {
                Plan::Say(format!(
                    "该操作使用 /ai admin memory {}。",
                    found.command.name
                ))
            }
            Ok(_) => managed(line, who, "/ai "),
        };
    }
    match OWN.iter().find(|name| first.eq_ignore_ascii_case(name)) {
        Some(name) => Plan::Own(name, rest.to_owned()),
        None if UNAVAILABLE
            .iter()
            .any(|name| first.eq_ignore_ascii_case(name)) =>
        {
            Plan::Say(refusal(unavailable().as_ref()))
        }
        None => Plan::Say("未知命令，请使用 /ai help 查看帮助。".into()),
    }
}

/// Commands and handbook pages for the same words.
fn find(about: &str) -> String {
    let mut lines = ops::pages(about);
    lines.push(catalog::search(about));
    lines.join("\n")
}

fn managed(line: &str, who: &Caller, prefix: &'static str) -> Plan {
    let found = match catalog::parse(line) {
        Ok(found) => found,
        Err(text) => return Plan::Say(text),
    };
    if found.command.who == Who::Superuser && !who.admin {
        return Plan::Say(format!("“{}”只限超级管理员。", found.title()));
    }
    if found.command.private && !who.private {
        return Plan::Say(format!(
            "“{}”的结果含私人内容，只在私聊里返回。",
            found.title()
        ));
    }
    if found.command.irreversible && !who.confirmed {
        return Plan::Ask(found);
    }
    Plan::Run(found, prefix)
}

/// The answer for a refusal. A code the management domain gives has its own words; anything else is
/// internal and is not repeated in chat.
fn refusal(error: &(dyn std::error::Error + Send + Sync + 'static)) -> String {
    if let Some(said) = error.downcast_ref::<Said>() {
        return said.0.clone();
    }
    if let Some(refused) = error.downcast_ref::<crate::tools::contract::Refusal>() {
        return refused.message.clone();
    }
    if error.is::<crate::Refused>() {
        return format!("操作未完成：{}", crate::said(error));
    }
    let code = error.to_string();
    let words = match code.as_str() {
        "unauthenticated" => "身份已经失效。",
        "forbidden" => "执行时你已经没有这项权限，没有修改。",
        "not_found" | "device_not_found" => "没有找到这个对象，核对编号。",
        "validation_error" | "invalid_command_body" | "invalid_request_id" => {
            "参数或当前配置不合法，没有修改。"
        }
        "version_conflict" => "刚被别处改过，没有覆盖。先重新查看，再决定要不要改。",
        "request_conflict" => "这次请求已经执行过另一个内容，没有再执行。",
        "state_mismatch" => "当前状态对不上，没有修改。",
        "precondition_failed" => "当前状态不允许这个操作，没有修改。",
        "secret_not_readable" => "密钥不能在聊天里读取。",
        "configuration_unavailable" | "control_unavailable" | "operation_unavailable" => {
            "这个功能现在不可用。"
        }
        _ => return "操作未完成：没有完成。".into(),
    };
    format!("操作未完成：{code}。{words}")
}

/// A refusal in words meant for the sender, and the code a model reads beside them.
#[derive(Debug)]
struct Said(String, &'static str);
impl std::fmt::Display for Said {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}
impl std::error::Error for Said {}
fn said(text: impl Into<String>) -> Failure {
    coded("not_done", text)
}
fn coded(code: &'static str, text: impl Into<String>) -> Failure {
    Box::new(Said(text.into(), code))
}
fn unavailable() -> Failure {
    "operation_unavailable".into()
}
fn others() -> Failure {
    said("只能看或改自己的；别人的只限超级管理员。")
}

/// A confirmed command says that it ran, or that it did not.
fn worded(who: &Caller, title: &str, result: Result<String>) -> String {
    match (result, who.confirmed) {
        (Ok(text), false) => text,
        (Ok(text), true) => format!("已执行 {title}。\n{text}"),
        (Err(e), false) => refusal(e.as_ref()),
        (Err(e), true) => format!("没有执行 {title}：{}", refusal(e.as_ref())),
    }
}

async fn finish(conn: &mut SqliteConnection, who: &Caller, state: &str, text: &str) -> Result<()> {
    reply(conn, who.event, &who.execution, &who.actor, text).await?;
    sqlx::query("UPDATE chat_commands SET state=? WHERE event=? AND state='pending'")
        .bind(state)
        .bind(who.event)
        .execute(conn)
        .await?;
    Ok(())
}

/// End the command's savepoint: a refused command leaves nothing behind.
async fn close(conn: &mut SqliteConnection, result: Result<String>) -> Result<Result<String>> {
    if result.is_err() {
        sqlx::query("ROLLBACK TO chat_command")
            .execute(&mut *conn)
            .await?;
    }
    sqlx::query("RELEASE chat_command").execute(conn).await?;
    Ok(result)
}

pub async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<serde_json::Value> {
    match change {
        Change::Settle(event, text, ran) => {
            let (who, _) = caller(conn, *event).await?;
            if let Some(ran) = ran {
                changes::answered(conn, &who, &ran.found, &ran.answer, &ran.detail).await?;
            }
            finish(conn, &who, "done", text).await?;
        }
        Change::DeleteSecret(event, title, saves) => {
            let (who, _) = caller(conn, *event).await?;
            let text = secrets::delete(conn, saves).await?;
            finish(conn, &who, "done", &worded(&who, title, Ok(text))).await?;
        }
        Change::Trial {
            source,
            profile,
            result: Some(result),
        } => {
            sqlx::query("UPDATE chat_trials SET result=? WHERE source=? AND profile=?")
                .bind(result.to_string())
                .bind(source)
                .bind(profile)
                .execute(conn)
                .await?;
        }
        Change::Trial {
            source,
            profile,
            result: None,
        } => {
            let new = sqlx::query(
                "INSERT INTO chat_trials(source,profile) VALUES(?,?) ON CONFLICT DO NOTHING",
            )
            .bind(source)
            .bind(profile)
            .execute(&mut *conn)
            .await?
            .rows_affected();
            let known: Option<String> =
                sqlx::query_scalar("SELECT result FROM chat_trials WHERE source=? AND profile=?")
                    .bind(source)
                    .bind(profile)
                    .fetch_one(conn)
                    .await?;
            let known: Option<serde_json::Value> =
                known.map(|text| serde_json::from_str(&text)).transpose()?;
            return Ok(json!({"new":new == 1,"result":known}));
        }
        Change::Ask(event, text, impact) => {
            let (who, _) = caller(conn, *event).await?;
            sqlx::query("UPDATE chat_commands SET line=coalesce(?,line),seen=? WHERE event=?")
                .bind(&impact.line)
                .bind(serde_json::to_string(&impact.preview)?)
                .bind(event)
                .execute(&mut *conn)
                .await?;
            finish(conn, &who, "asked", text).await?;
        }
        Change::Review(review) => skills::keep(conn, review).await?,
        Change::Session(id, failed) => wishes::apply(conn, *id, failed.as_deref()).await?,
        Change::Abandon(event) => {
            sqlx::query("UPDATE chat_commands SET state='done' WHERE event=? AND state='pending'")
                .bind(event)
                .execute(&mut *conn)
                .await?;
            sqlx::query("UPDATE memory_command_events SET reply_state='failed' WHERE event=? AND reply_state IS NULL")
                .bind(event)
                .execute(conn)
                .await?;
        }
        Change::Perform(event) => {
            let (who, line) = caller(conn, *event).await?;
            effects::authorize(conn, &who.execution, &who.actor, true).await?;
            let (title, result) = match plan(&line, &who) {
                Plan::Say(text) => (String::new(), Ok(text)),
                Plan::Run(found, prefix) => {
                    sqlx::query("SAVEPOINT chat_command")
                        .execute(&mut *conn)
                        .await?;
                    let result = local::apply(conn, &who, &found, prefix).await;
                    let result = close(conn, result).await?;
                    if result.is_ok() && night::waits(conn, &who, &found).await? {
                        return Ok(serde_json::Value::Null);
                    }
                    (found.title(), result)
                }
                Plan::Own(name, rest) => {
                    sqlx::query("SAVEPOINT chat_command")
                        .execute(&mut *conn)
                        .await?;
                    let result = local::own(conn, &who, name, &rest).await;
                    (name.to_owned(), close(conn, result).await?)
                }
                Plan::Ask(_) => return Err("state_mismatch".into()),
            };
            let text = worded(&who, &title, result);
            finish(conn, &who, "done", &text).await?;
        }
    }
    Ok(serde_json::Value::Null)
}

/// Where a command runs: in the writer's own transaction, or here with an answer to store.
enum Way {
    Inside,
    Outside(Result<String>, Option<Ran>),
}

async fn way(store: &Store, who: &Caller, found: Found, prefix: &'static str) -> Way {
    if local::holds(&found) {
        // Yuki's own skill call was screened where it was reviewed.
        let screened = if who.call.is_none() {
            skills::typed(store, who, &found).await
        } else {
            Ok(())
        };
        return match screened {
            Ok(()) => Way::Inside,
            Err(error) => Way::Outside(Err(error), None),
        };
    }
    let mut found = found;
    let mut seen = who.seen.domain.clone();
    if found.family.name == "undo" {
        match undo(store, who, &found.rest, prefix).await {
            Ok(Undo::Inside) => return Way::Inside,
            Ok(Undo::Answer(text)) => return Way::Outside(Ok(text), None),
            Ok(Undo::Run(reverse, left)) => {
                found = reverse;
                seen = left;
            }
            Err(error) => return Way::Outside(Err(error), None),
        }
    }
    match run::run(store, who, &found, prefix, seen).await {
        Ok(answer) if found.command.changes => {
            let text = answer.text.clone();
            Way::Outside(
                Ok(text),
                Some(Ran {
                    found,
                    answer: answer.text,
                    detail: answer.detail,
                }),
            )
        }
        result => Way::Outside(result.map(|answer| answer.text), None),
    }
}

enum Undo {
    Inside,
    Answer(String),
    /// What takes it back, and what the change left, which must still be so.
    Run(Found, Vec<Seen>),
}

/// Find what takes a change back. A repeat of a request that already ran takes nothing more back.
async fn undo(store: &Store, who: &Caller, asked: &str, prefix: &'static str) -> Result<Undo> {
    let mut reader = store.readers().acquire().await?;
    if let Some(text) = changes::done(&mut reader, who).await? {
        return Ok(Undo::Answer(text));
    }
    let ran = crate::operator::domain::settled(&mut reader, &who.actor, &who.request()).await?;
    if ran.is_some() {
        // A model file's save is on record only once it is answered, and still has its whole answer.
        if let Ok(found) = reversal("model rollback", who, prefix)
            && crate::model::profile_store::resume(store, who.authority(), who.request())
                .await
                .is_ok_and(|earlier| !earlier.is_null())
        {
            return Ok(Undo::Run(found, Vec::new()));
        }
        return Ok(Undo::Answer("原请求已有成功回执，没有重复执行。".into()));
    }
    let reverse = changes::reverse(&mut reader, who, word(asked).0).await?;
    drop(reader);
    let found = reversal(&reverse.line, who, prefix)?;
    if local::holds(&found) {
        return Ok(Undo::Inside);
    }
    Ok(Undo::Run(found, reverse.still))
}

/// The command that takes a change back, which its sender must be allowed as any other.
fn reversal(line: &str, who: &Caller, prefix: &'static str) -> Result<Found> {
    match managed(line, who, prefix) {
        Plan::Run(found, _) => Ok(found),
        Plan::Say(text) => Err(said(text)),
        _ => Err("state_mismatch".into()),
    }
}

/// Settings changed in this store are read again once the change is committed.
async fn reread(store: &Store, found: &'static str) -> Result<()> {
    if matches!(found, "config" | "undo" | "link") {
        crate::settings::stored::reread(store).await?;
    }
    Ok(())
}

/// A command as a line of its own.
fn written(title: &str, rest: &str) -> String {
    format!("admin {title} {rest}").trim_end().to_owned()
}

/// Something done once for a request outside this store: on record before it is done, then with what came
/// of it. The answer says whether it is `new`, and the earlier result if there is one.
async fn attempted(
    store: &Store,
    who: &Caller,
    what: &str,
    result: Option<serde_json::Value>,
) -> Result<serde_json::Value> {
    // Asked for twice in one message, it is still the same.
    let source = match who.event {
        NO_MESSAGE => who.source(),
        event => event.to_string(),
    };
    let change = Change::Trial {
        source,
        profile: what.into(),
        result,
    };
    store.write(Mutation::Command(Box::new(change))).await
}

/// Show what an irreversible command would do and wait for its sender. `stale` is why the one they had
/// confirmed did not run.
async fn review(store: &Store, who: &Caller, found: &Found, stale: Option<String>) -> Change {
    match run::impact(store, who, found).await {
        Ok(mut impact) => {
            let mut text = format!("{}\n请单独回复“确认 {}”后执行。", impact.affects, who.event);
            if let Some(stale) = stale {
                text = format!("{stale}\n\n现在的情况：{text}");
                // The message is a confirmation and does not say what would run.
                impact
                    .line
                    .get_or_insert_with(|| written(&found.title(), &found.rest));
            }
            Change::Ask(who.event, text, impact)
        }
        Err(e) => Change::Settle(
            who.event,
            stale.unwrap_or_else(|| refusal(e.as_ref())),
            None,
        ),
    }
}

/// A `secret delete` as its writer applies it, or the answer to one that names nothing usable.
async fn delete_secret(store: &Store, who: &Caller, title: &str, rest: &str) -> Change {
    let saves = async { secrets::chosen(store, &secrets::owners(store, who).await?, rest).await };
    match saves.await {
        Ok(saves) => Change::DeleteSecret(who.event, title.into(), saves),
        Err(error) => Change::Settle(who.event, worded(who, title, Err(error)), None),
    }
}

async fn step(store: &Store, event: i64) -> Result<()> {
    let (who, line) = {
        let mut reader = store.readers().acquire().await?;
        caller(&mut reader, event).await?
    };
    let mut family = "";
    let change = match plan(&line, &who) {
        Plan::Say(text) => Change::Settle(event, text, None),
        Plan::Ask(found) => review(store, &who, &found, None).await,
        Plan::Own("secret", rest)
            if who.private
                && word(&rest).0.eq_ignore_ascii_case("delete")
                && secrets::plain(&rest) =>
        {
            delete_secret(store, &who, "secret delete", word(&rest).1).await
        }
        Plan::Run(found, _) if found.title() == "secret delete" => {
            delete_secret(store, &who, "secret delete", &found.rest).await
        }
        Plan::Own("secret", rest) => {
            let result = secrets::receive(store, &who, &rest).await;
            Change::Settle(event, worded(&who, "secret", result), None)
        }
        Plan::Own(name, _) if name != "status" => {
            family = name;
            Change::Perform(event)
        }
        Plan::Run(found, prefix) => {
            family = &found.family.name;
            let title = found.title();
            let asked = found.clone();
            if night::waits(&mut *store.readers().acquire().await?, &who, &found).await? {
                return Ok(());
            }
            match way(store, &who, found, prefix).await {
                Way::Inside => Change::Perform(event),
                // What they confirmed is no longer what would happen, so they see it again.
                Way::Outside(Err(error), _)
                    if who.confirmed && error.to_string() == "version_conflict" =>
                {
                    let stale = worded(&who, &title, Err(error));
                    review(store, &who, &asked, Some(stale)).await
                }
                Way::Outside(result, ran) => {
                    Change::Settle(event, worded(&who, &title, result), ran)
                }
            }
        }
        Plan::Own(..) => Change::Settle(event, run::status(store).await, None),
    };
    let deleted = matches!(change, Change::DeleteSecret(..));
    store.write(Mutation::Command(Box::new(change))).await?;
    if deleted {
        secrets::clean(store).await;
    }
    if starts(&line, &["secret"]) {
        secrets::settled(event);
    }
    reread(store, family).await
}

pub fn start(store: Store) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        let mut tick = tokio::time::interval(Duration::from_millis(200));
        tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        loop {
            tick.tick().await;
            let rows: std::result::Result<Vec<i64>, _> = sqlx::query_scalar(
                "SELECT c.event FROM chat_commands c WHERE c.state='pending'
                 AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source IN(c.event,c.confirms))
                 ORDER BY c.event LIMIT 16",
            )
            .fetch_all(store.readers())
            .await;
            let Ok(rows) = rows else { continue };
            for event in rows {
                // A sender who lost their route or account since is not answered.
                if step(&store, event).await.is_err() {
                    let _ = store
                        .write(Mutation::Command(Box::new(Change::Abandon(event))))
                        .await;
                }
            }
        }
    })
}
