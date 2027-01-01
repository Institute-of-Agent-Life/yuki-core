//! Commands whose whole effect is in this store, run in the transaction that stores their reply.
use super::{Caller, Found, catalog::word, changes, others, said, secrets, settings, unavailable};
use crate::{
    Result,
    host::personal::{chat, credentials},
    work::{delegation, schedule},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

const PAGE: i64 = 20;

pub(super) fn holds(found: &Found) -> bool {
    match found.family.name.as_str() {
        "automation" | "share" | "computer" | "device" | "route" | "agent" | "delegation"
        | "trace" | "changes" | "config" | "skill" | "preference" | "group" | "session" => true,
        "update" => !found.command.name.is_empty(),
        "memory" => {
            crate::memory::commands::MORE.contains(&found.command.name.as_str())
                || crate::memory::commands::FACTS.contains(&found.command.name.as_str())
                || super::night::holds(found)
        }
        _ => false,
    }
}

fn pretty(value: &Value) -> Result<String> {
    Ok(serde_json::to_string_pretty(value)?)
}

fn number(text: &str, what: &str) -> Result<i64> {
    text.trim_start_matches('#')
        .parse::<i64>()
        .ok()
        .filter(|n| *n > 0)
        .ok_or_else(|| said(format!("{what}必须是正整数。")))
}

/// The page a listing asked for, from 1.
fn offset(text: &str) -> Result<i64> {
    if text.is_empty() {
        return Ok(0);
    }
    let page = number(text, "页码")?;
    page.checked_sub(1)
        .and_then(|n| n.checked_mul(PAGE))
        .ok_or_else(|| said("页码太大。"))
}

fn time(ms: Option<i64>) -> Result<String> {
    ms.map_or(Ok("无".into()), |ms| credentials::stamp(ms / 1000))
}

fn sender<'a>(who: &'a Caller, request: &'a str) -> chat::Sender<'a> {
    chat::Sender {
        actor: &who.actor,
        root: &who.root,
        admin: who.admin,
        entry: &who.entry,
        request,
    }
}

pub(super) async fn apply(
    conn: &mut SqliteConnection,
    who: &Caller,
    found: &Found,
    prefix: &'static str,
) -> Result<String> {
    if found.family.name == "undo" {
        if let Some(text) = changes::done(conn, who).await? {
            return Ok(text);
        }
        let reverse = changes::reverse(conn, who, word(&found.rest).0).await?;
        let found = super::reversal(&reverse.line, who, prefix)?;
        return Box::pin(apply(conn, who, &found, prefix)).await;
    }
    if found.family.name == "config" {
        return settings::run(conn, who, prefix, &found.command.name, &found.rest).await;
    }
    if super::night::holds(found) {
        return super::night::apply(conn, who, found, prefix).await;
    }
    if found.family.name == "session" {
        if who.call.is_some() {
            return super::wishes::make(conn, who, found).await;
        }
        // Main runs a typed `session new` and `session compact`; what comes here is not one of them.
        if found.command.name != "stop" {
            return Err(said(super::catalog::usage(
                prefix,
                found.family,
                found.command,
            )));
        }
        return own(conn, who, &found.command.name, &found.rest).await;
    }
    let facts = &crate::memory::commands::FACTS;
    if found.family.name == "memory" && facts.contains(&found.command.name.as_str()) {
        let name = found.command.name.as_str();
        if who.event == super::NO_MESSAGE
            && matches!(name, "add" | "update" | "correct" | "restore")
        {
            // What they said is the evidence, and a schedule says nothing.
            return Err(said("需本人当轮发消息要求，定时任务不能执行。"));
        }
        // The memory keeps its own history, so its text is not written into the list of changes.
        let line = format!("{} {}", found.command.name, found.rest);
        let key = format!("memory-command:{}", who.source());
        let asked = (who.event, key.as_str());
        let answer =
            crate::memory::commands::asked(conn, asked, &who.execution, &who.actor, &line).await?;
        return pretty(&answer);
    }
    let before = state(conn, who, found).await?;
    let text = perform(conn, who, found, prefix).await?;
    if found.command.changes {
        note(conn, who, found, before, &text).await?;
    }
    Ok(text)
}

/// What a command is about to change, read as `undo` compares it.
async fn state(conn: &mut SqliteConnection, who: &Caller, found: &Found) -> Result<Value> {
    let (first, second) = word(&found.rest);
    Ok(match found.title().as_str() {
        "route set" => {
            let request = who.request();
            chat::run(conn, &sender(who, &request), "route show", word(second).0).await?
        }
        title if title.starts_with("automation ") => {
            let status: Option<String> =
                sqlx::query_scalar("SELECT status FROM schedules WHERE id=?")
                    .bind(first.trim_start_matches('#').parse::<i64>().unwrap_or(0))
                    .fetch_optional(conn)
                    .await?;
            json!(status)
        }
        // A grant already ended, or one that already stands, is not changed again.
        "share grant" | "share revoke" => {
            json!(standing(conn, "agent_shares").await?)
        }
        "computer grant" | "computer revoke" => {
            json!(standing(conn, "personal_computer_grants").await?)
        }
        _ => Value::Null,
    })
}

async fn standing(conn: &mut SqliteConnection, table: &str) -> Result<i64> {
    Ok(sqlx::query_scalar(&format!(
        "SELECT count(*) FROM {table} WHERE revoked IS NULL"
    ))
    .fetch_one(conn)
    .await?)
}

async fn note(
    conn: &mut SqliteConnection,
    who: &Caller,
    found: &Found,
    before: Value,
    text: &str,
) -> Result<()> {
    let (first, second) = word(&found.rest);
    let title = found.title();
    let after = state(conn, who, found).await?;
    let answer: Value = serde_json::from_str(text).unwrap_or_default();
    let ran = title == "automation run" && text.starts_with("任务已进入");
    if before == after && !before.is_null() && !ran {
        return Ok(());
    }
    let (target, before, after) = match title.as_str() {
        "route set" => {
            let person = word(second).0;
            let person: String =
                sqlx::query_scalar("SELECT coalesce(current_root,id) FROM persons WHERE id=?")
                    .bind(if person.is_empty() {
                        who.root.as_str()
                    } else {
                        person
                    })
                    .fetch_one(&mut *conn)
                    .await?;
            (person, before, after)
        }
        "share grant" | "computer grant" => {
            let id = answer["id"].as_str().or(answer["grant_id"].as_str());
            let id = id.ok_or("state_mismatch")?.to_owned();
            (id, json!("未授权"), json!("已授权"))
        }
        "share revoke" | "computer revoke" => (first.to_owned(), json!("已授权"), json!("已收回")),
        title if title.starts_with("automation ") => {
            (first.trim_start_matches('#').to_owned(), before, after)
        }
        _ => (first.to_owned(), Value::Null, json!("已执行")),
    };
    let made = changes::Record {
        command: &title,
        target: &target,
        before,
        after,
        detail: json!({}),
    };
    changes::record(conn, who, &made).await?;
    Ok(())
}

async fn perform(
    conn: &mut SqliteConnection,
    who: &Caller,
    found: &Found,
    prefix: &'static str,
) -> Result<String> {
    let (name, rest) = (found.command.name.as_str(), found.rest.as_str());
    match found.family.name.as_str() {
        "automation" => automation(conn, who, name, rest).await,
        "delegation" => delegations(conn, who, name, rest).await,
        "group" => group(conn, who, name == "enable", rest).await,
        "trace" => trace(conn, who, name, rest).await,
        "changes" => changes::list(conn, who, rest).await,
        "skill" => super::skills::chat(conn, who, found).await,
        "preference" => super::preferences::chat(conn, who, found, prefix).await,
        "memory" => {
            let value = crate::memory::commands::more(
                conn,
                &who.execution,
                &who.actor,
                &who.root,
                who.admin,
                name,
                rest,
            )
            .await?;
            pretty(&value)
        }
        _ => {
            let request = who.request();
            let title = found.title();
            pretty(&chat::run(conn, &sender(who, &request), &title, rest).await?)
        }
    }
}

async fn automation(
    conn: &mut SqliteConnection,
    who: &Caller,
    name: &str,
    rest: &str,
) -> Result<String> {
    let (first, after) = word(rest);
    if matches!(name, "list" | "completed") {
        let all = first == "all";
        if all && !who.admin {
            return Err(others());
        }
        let skip = offset(if all { after } else { first })?;
        let rows = sqlx::query(
            "SELECT s.id,s.status,s.next_due,v.name FROM schedules s
             JOIN schedule_versions v ON v.schedule=s.id AND v.version=s.version
             LEFT JOIN persons p ON p.id=s.owner
             WHERE v.goal IS NOT NULL AND (?1 OR coalesce(p.current_root,p.id)=?2)
              AND (s.status IN('active','paused'))=?3 ORDER BY s.id DESC LIMIT ?4 OFFSET ?5",
        )
        .bind(all)
        .bind(&who.root)
        .bind(name == "list")
        .bind(PAGE)
        .bind(skip)
        .fetch_all(conn)
        .await?;
        if rows.is_empty() {
            return Ok(if name == "list" {
                "当前没有运行中或已暂停的自动化任务。\n已结束任务：/ai automation completed"
            } else {
                "已结束历史为空。"
            }
            .into());
        }
        let mut lines = vec![
            if name == "list" {
                "最近当前任务："
            } else {
                "已结束任务："
            }
            .to_owned(),
        ];
        for row in rows {
            lines.push(format!(
                "[ID {}] [{}] {}；下次：{}",
                row.try_get::<i64, _>("id")?,
                row.try_get::<&str, _>("status")?,
                schedule::label(row.try_get("id")?, row.try_get("name")?),
                time(row.try_get("next_due")?)?
            ));
        }
        return Ok(lines.join("\n"));
    }
    let id = number(first, "任务编号")?;
    let owned: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM schedules s LEFT JOIN persons p ON p.id=s.owner
         WHERE s.id=? AND (? OR coalesce(p.current_root,p.id)=?))",
    )
    .bind(id)
    .bind(who.admin)
    .bind(&who.root)
    .fetch_one(&mut *conn)
    .await?;
    // Another person's task is not told apart from one that does not exist.
    if !owned {
        return Err("not_found".into());
    }
    let action = match name {
        "show" => return pretty(&schedule::definition(conn, id).await?),
        "history" => {
            let cursor = offset(after)?.to_string();
            let found = schedule::history(conn, id, Some(PAGE), Some(&cursor)).await?;
            let runs = found["runs"].as_array().ok_or("state_mismatch")?;
            if runs.is_empty() {
                return Ok("该任务暂无执行记录。".into());
            }
            return pretty(&found);
        }
        "pause" => schedule::Action::Pause,
        "resume" => schedule::Action::Resume,
        "cancel" => schedule::Action::Cancel,
        "run" => schedule::Action::RunNow,
        _ => return Err(unavailable()),
    };
    let now = credentials::now()? * 1000;
    let changed = schedule::state_change(conn, id, action, now).await?;
    Ok(match (name, changed) {
        ("pause", true) => "任务已暂停。",
        ("resume", true) => "任务已恢复。",
        ("resume", false) => "该任务不能恢复。",
        ("cancel", true) => "任务已取消。",
        ("run", true) => "任务已进入待执行队列。",
        ("run", false) => "该任务不能立即执行。",
        _ => "任务状态没有改变。",
    }
    .into())
}

/// The one switch of a group, by the Space it is known by here.
async fn group(
    conn: &mut SqliteConnection,
    who: &Caller,
    enable: bool,
    target: &str,
) -> Result<String> {
    let here = target.eq_ignore_ascii_case("current");
    let entry: Option<(String, String)> = sqlx::query_as(
        "SELECT d.space,e.bot_stage FROM entries d JOIN events e ON e.entry_id=d.id WHERE d.scope='group'
          AND CASE WHEN ?1 THEN d.id=?2 ELSE d.space=?3 END ORDER BY e.id DESC LIMIT 1",
    )
    .bind(here)
    .bind(&who.entry)
    .bind(target)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((space, stage)) = entry else {
        return Err(said(if here {
            "当前消息不在群聊中。"
        } else {
            "没有收到过这个群的消息，核对 Space ID。"
        }));
    };
    match crate::ingress::group_recovery::switch(conn, &space, &stage, enable).await? {
        Some(changed) => Ok(crate::ingress::group_recovery::switched(
            &space,
            changed != enable,
            enable,
        )),
        None => Err(said(
            "这个群还没有接收它的机器人账号，请由管理员在群里发 /ai on。",
        )),
    }
}

async fn delegations(
    conn: &mut SqliteConnection,
    who: &Caller,
    name: &str,
    rest: &str,
) -> Result<String> {
    let first = word(rest).0;
    if name == "list" {
        let rows = sqlx::query(
            "SELECT d.work,d.agent,d.relationship,d.state,w.goal,w.status FROM work_delegations d
             JOIN work_nodes w ON w.id=d.work JOIN persons p ON p.id=w.principal
             WHERE w.goal IS NOT NULL AND (? OR coalesce(p.current_root,p.id)=?)
              AND NOT EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event WHERE s.work=w.id)
             ORDER BY d.created DESC,d.work LIMIT ? OFFSET ?",
        )
        .bind(who.admin)
        .bind(&who.root)
        .bind(PAGE)
        .bind(offset(first)?)
        .fetch_all(conn)
        .await?;
        let items = rows
            .iter()
            .map(|r| {
                Ok(json!({"id":r.try_get::<String,_>("work")?,"agent":r.try_get::<String,_>("agent")?,
                    "relationship":r.try_get::<String,_>("relationship")?,"state":r.try_get::<String,_>("state")?,
                    "goal":r.try_get::<String,_>("goal")?,"status":r.try_get::<String,_>("status")?}))
            })
            .collect::<Result<Vec<_>>>()?;
        return pretty(&json!({"items":items}));
    }
    let manager: String = sqlx::query_scalar(
        "SELECT w.owner_execution FROM work_delegations d JOIN work_nodes w ON w.id=d.work
         JOIN persons p ON p.id=w.principal WHERE d.work=? AND (? OR coalesce(p.current_root,p.id)=?)",
    )
    .bind(first)
    .bind(who.admin)
    .bind(&who.root)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or("not_found")?;
    let stopped = delegation::close(
        conn,
        None,
        &manager,
        &format!("chat-command:{}", who.source()),
        first,
        "cancelled",
        "stopped by a chat command",
    )
    .await?;
    pretty(&stopped)
}

/// A turn's recorded steps: their kinds, targets and states, never what they carried.
async fn trace(
    conn: &mut SqliteConnection,
    who: &Caller,
    name: &str,
    rest: &str,
) -> Result<String> {
    let (first, _) = word(rest);
    if name == "list" {
        let rows = sqlx::query(
            "SELECT e.id,e.observed_at,x.state FROM executions x JOIN events e ON e.id=x.source
             JOIN persons p ON p.id=x.original_actor WHERE coalesce(p.current_root,p.id)=? AND e.entry_id=? AND e.id<?
              AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)
             ORDER BY e.id DESC LIMIT ? OFFSET ?",
        )
        .bind(&who.root)
        .bind(&who.entry)
        .bind(who.event)
        .bind(PAGE)
        .bind(offset(first)?)
        .fetch_all(conn)
        .await?;
        if rows.is_empty() {
            return Ok("这里没有你的运行记录。".into());
        }
        let mut lines = Vec::new();
        for row in rows {
            lines.push(format!(
                "{} · {} · {}",
                row.try_get::<i64, _>("id")?,
                time(row.try_get("observed_at")?)?,
                row.try_get::<&str, _>("state")?
            ));
        }
        return Ok(lines.join("\n"));
    }
    let asked = if first.is_empty() {
        None
    } else {
        Some(number(first, "编号")?)
    };
    let row = sqlx::query(
        "SELECT e.id,x.id AS execution,x.state,x.cancelled FROM executions x JOIN events e ON e.id=x.source
         JOIN persons p ON p.id=x.original_actor WHERE e.id<?1 AND (?2 IS NULL OR e.id=?2)
          AND ((?3 AND ?2 IS NOT NULL) OR (coalesce(p.current_root,p.id)=?4 AND e.entry_id=?5))
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)
         ORDER BY e.id DESC LIMIT 1",
    )
    .bind(who.event)
    .bind(asked)
    .bind(who.admin)
    .bind(&who.root)
    .bind(&who.entry)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or("not_found")?;
    let execution: String = row.try_get("execution")?;
    let requests: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM model_requests m JOIN activations a ON a.id=m.activation WHERE a.execution=?",
    )
    .bind(&execution)
    .fetch_one(&mut *conn)
    .await?;
    let steps: Vec<(String, String, String)> = sqlx::query_as(
        "SELECT action,target,state FROM operations WHERE namespace=? ORDER BY rowid LIMIT 40",
    )
    .bind(&execution)
    .fetch_all(conn)
    .await?;
    let mut lines = vec![format!(
        "编号 {} · {}{} · 模型请求 {requests} 次",
        row.try_get::<i64, _>("id")?,
        row.try_get::<&str, _>("state")?,
        if row.try_get("cancelled")? {
            "（已取消）"
        } else {
            ""
        }
    )];
    for (n, (action, target, state)) in steps.iter().enumerate() {
        lines.push(format!("{}. {action} {target} · {state}", n + 1));
    }
    Ok(lines.join("\n"))
}

pub(super) async fn own(
    conn: &mut SqliteConnection,
    who: &Caller,
    name: &str,
    rest: &str,
) -> Result<String> {
    match name {
        "ping" => {
            let started = std::time::Instant::now();
            sqlx::query("SELECT 1").execute(conn).await?;
            Ok(format!("pong ({} ms)", started.elapsed().as_millis()))
        }
        "link" => {
            if !who.private {
                return Err(said("请在私聊中使用 /ai link。"));
            }
            // A client of this Host is bound already and has its own page for codes (upstream processor.py).
            let client: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM events e JOIN accounts a ON a.id=e.account_id
                 WHERE e.id=? AND a.platform IN('app','acp'))",
            )
            .bind(who.event)
            .fetch_one(&mut *conn)
            .await?;
            if client {
                return Err(said("未知命令，请使用 /ai help 查看帮助。"));
            }
            let request = who.request();
            if !rest.is_empty() {
                // Only a person types a code: Yuki never claims one for them.
                if who.call.is_some() {
                    return Err(unavailable());
                }
                return claim(conn, &sender(who, &request), rest).await;
            }
            let code = chat::link(conn, &sender(who, &request)).await?;
            Ok(secrets::issued(&code))
        }
        "stop" => {
            // What runs in this conversation and the Work open in it, whoever asked for them. What came after the
            // message that stops is not meant by it, however late this runs.
            let stopped = sqlx::query(
                "UPDATE executions SET cancelled=1,state='held' WHERE NOT cancelled AND work_id IS NULL
                 AND state IN('pending','running') AND source<?
                 AND id IN(SELECT execution FROM main_turns WHERE conversation=?)",
            )
            .bind(who.event)
            .bind(&who.entry)
            .execute(&mut *conn)
            .await?
            .rows_affected();
            let key = format!("chat-stop:{}", who.source());
            let works =
                crate::work::management::stop_open(conn, &who.entry, Some(who.event), &key).await?;
            // A message from before that has no turn yet is ended where Main would admit it.
            let unheard: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM accepted_sources s JOIN events e ON e.id=s.event_id
                  JOIN assignments a ON a.id=e.actor_stage AND a.status='active' JOIN assignments b ON b.id=e.bot_stage AND b.status='active'
                  JOIN persons p ON p.id=e.raw_actor AND p.enabled JOIN persons r ON r.id=coalesce(p.current_root,p.id) AND r.enabled
                  WHERE e.entry_id=?1 AND e.id<?2
                  AND NOT EXISTS(SELECT 1 FROM main_inputs WHERE event=e.id) AND NOT EXISTS(SELECT 1 FROM executions WHERE source=e.id)
                  AND NOT EXISTS(SELECT 1 FROM work_wait_routed WHERE event=e.id) AND NOT EXISTS(SELECT 1 FROM work_explicit_answers WHERE event=e.id)
                  AND NOT EXISTS(SELECT 1 FROM limited_inputs WHERE event=e.id) AND NOT EXISTS(SELECT 1 FROM host_command_events WHERE event=e.id)
                  AND NOT EXISTS(SELECT 1 FROM main_controls WHERE event=e.id) AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id))",
            )
            .bind(&who.entry)
            .bind(who.event)
            .fetch_one(&mut *conn)
            .await?;
            // The boundary holds with what it cancelled, and not without.
            sqlx::query("UPDATE chat_commands SET stop='done' WHERE event=?")
                .bind(who.event)
                .execute(&mut *conn)
                .await?;
            Ok(if stopped > 0 || works > 0 || unheard {
                "已取消当前 AI 请求。"
            } else {
                "当前没有正在处理的 AI 请求。"
            }
            .into())
        }
        "whoami" => {
            if !rest.is_empty() {
                return Err(said("该命令不接受参数，只能查看发送者本人。"));
            }
            whoami(conn, who).await
        }
        _ => Err(unavailable()),
    }
}

/// `/ai link <code>`: the account it is sent from proves itself, the code proves the other side. Of the code only its
/// digest is in the line.
async fn claim(conn: &mut SqliteConnection, from: &chat::Sender<'_>, code: &str) -> Result<String> {
    let Some(code) = secrets::digest(code) else {
        return Err(said(LINK));
    };
    match linked(chat::claim(conn, from, code).await)? {
        (true, text) => Ok(text.into()),
        (false, text) => Err(said(text)),
    }
}

pub(crate) const LINK: &str = "用法：/ai link，或 /ai link <绑定码>。";

/// Whether a code was claimed, and what its sender reads of it.
pub(crate) fn linked(claimed: Result<bool>) -> Result<(bool, &'static str)> {
    match claimed {
        Ok(true) => Ok((true, "身份已合并，原入口、会话和执行记录继续保留。")),
        Ok(false) => Ok((true, "账号已绑定到目标身份。")),
        Err(e) if e.to_string() == "unauthenticated" => Ok((
            false,
            "绑定码或当前身份不可用；码只可使用一次，过期后失效。",
        )),
        Err(e) if e.to_string() == "superuser_merge_direction" => Ok((
            false,
            "当前账号的身份有超管资格，绑定码所属身份没有，不能把超管身份并入对方。\
             请在超管一侧签发绑定码（私聊发送 /ai link 或在 App 中获取），\
             再用另一个账号发送 /ai link <绑定码>。",
        )),
        Err(e) => Err(e),
    }
}

async fn whoami(conn: &mut SqliteConnection, who: &Caller) -> Result<String> {
    let row = sqlx::query(
        "SELECT r.name,c.platform,c.native,json_extract(e.envelope,'$.sender.nickname') AS nickname,
          (SELECT count(*) FROM memory_facts f JOIN persons q ON q.id=f.person WHERE f.kind='person' AND f.status='active' AND coalesce(q.current_root,q.id)=r.id) AS facts,
          (SELECT count(*) FROM memory_group_relations g WHERE g.person=r.id) AS spaces
         FROM events e JOIN persons p ON p.id=e.raw_actor JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         JOIN accounts c ON c.id=e.account_id WHERE e.id=?",
    )
    .bind(who.event)
    .fetch_one(conn)
    .await?;
    let mut lines = vec![
        format!("Person：{}", who.root),
        format!(
            "当前平台：{}；账号：{}",
            row.try_get::<&str, _>("platform")?,
            row.try_get::<&str, _>("native")?
        ),
        format!(
            "当前昵称：{}",
            row.try_get::<Option<&str>, _>("nickname")?.unwrap_or("无")
        ),
        format!("当前场景：{}", if who.private { "私聊" } else { "群聊" }),
    ];
    // A group sees who is speaking, not what is remembered of them.
    if who.private {
        let name: &str = row.try_get("name")?;
        lines.push(format!(
            "已知别名：{}",
            if name.is_empty() { "无" } else { name }
        ));
        lines.push(format!("个人记忆数：{}", row.try_get::<i64, _>("facts")?));
        lines.push(format!(
            "群成员关系数：{}",
            row.try_get::<i64, _>("spaces")?
        ));
    }
    Ok(lines.join("\n"))
}
