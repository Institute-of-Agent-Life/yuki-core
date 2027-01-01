//! What management commands changed, and going back over it.
//!
//! A change is recorded in the transaction that stores the reply to its command. `undo` turns one
//! of them into the ordinary command that takes it back, which then runs with the rights the
//! person has now. A change that came after it is never overwritten.
use super::{Caller, Found, PAGE, catalog::word, others, said};
use crate::{Result, host::personal::credentials, operator::domain::Seen};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection, sqlite::SqliteRow};

pub(super) struct Record<'a> {
    pub command: &'a str,
    pub target: &'a str,
    pub before: Value,
    pub after: Value,
    /// What going back needs beyond the values: a scope, a revision, a request.
    pub detail: Value,
}

/// Minutes, as the listings show them.
pub(super) fn time(seconds: i64) -> Result<String> {
    let stamp = credentials::stamp(seconds)?;
    Ok(stamp.get(..16).unwrap_or(&stamp).replace('T', " "))
}

/// Record a change under its request, once, and give it its number.
pub(super) async fn record(
    conn: &mut SqliteConnection,
    who: &Caller,
    made: &Record<'_>,
) -> Result<i64> {
    let by = By {
        source: who.source(),
        author: Author::Person(who.actor.clone()),
    };
    written(conn, &by, made).await
}

/// Who changed something: a person in chat, or an operator, who is nobody's person.
pub(crate) enum Author {
    Person(String),
    Operator(String),
}

/// One request of theirs.
pub(crate) struct By {
    pub source: String,
    pub author: Author,
}

pub(super) async fn written(
    conn: &mut SqliteConnection,
    by: &By,
    made: &Record<'_>,
) -> Result<i64> {
    let (actor, principal) = match &by.author {
        Author::Person(person) => (Some(person), None),
        Author::Operator(principal) => (None, Some(principal)),
    };
    Ok(sqlx::query_scalar(
        "INSERT INTO chat_changes(source,actor,principal,command,target,before,after,detail,at) VALUES(?,?,?,?,?,?,?,?,?) RETURNING id",
    )
    .bind(&by.source)
    .bind(actor)
    .bind(principal)
    .bind(made.command)
    .bind(made.target)
    .bind(made.before.to_string())
    .bind(made.after.to_string())
    .bind(made.detail.to_string())
    .bind(credentials::now()?)
    .fetch_one(conn)
    .await?)
}

/// Record what a command of the management domain answered. One that changed nothing has no row.
pub(super) async fn answered(
    conn: &mut SqliteConnection,
    who: &Caller,
    found: &Found,
    text: &str,
    model: &Value,
) -> Result<()> {
    let answer = serde_json::from_str::<Value>(text).unwrap_or(Value::Null);
    let (change, result) = (&answer["change"], &answer["result"]);
    // The environment answers in words: what it was asked to do is under way, not done.
    let submitted = found.family.name == "environment" && found.command.changes;
    if !submitted && (!change.is_object() || result["changed"] == false) {
        return Ok(());
    }
    let recorded: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM chat_changes WHERE source=?)")
            .bind(who.source())
            .fetch_one(&mut *conn)
            .await?;
    if recorded {
        return Ok(());
    }
    if submitted {
        let made = Record {
            command: &found.title(),
            target: text.split(' ').nth(1).unwrap_or_default(),
            before: Value::Null,
            after: json!("已提交"),
            detail: json!({"request":who.request()}),
        };
        record(conn, who, &made).await?;
        return Ok(());
    }
    let title = found.title();
    let target = match result["resource_id"].as_str() {
        _ if title.starts_with("memory profile ") => format!(
            "{} {}",
            result["person_id"].as_str().unwrap_or(""),
            result["audience"].as_str().unwrap_or("")
        ),
        // Every model command writes one file; what it changed there tells them apart.
        Some(_) if title.starts_with("model ") && title != "model rollback" => {
            change["what"].as_str().unwrap_or_default().to_owned()
        }
        Some(id) => id.to_owned(),
        None => word(&found.rest).0.to_owned(),
    };
    let detail = json!({"request":who.request(),"revision":result["revision"],"undo":change["undo"],
        "version":result["version"],"locked":result["locked"],"was_locked":result["was_locked"],
        "person":result["effective_state"]["person_id"],"new":result["effective_state"]["created"],"model":model});
    record(
        conn,
        who,
        &Record {
            command: &title,
            target: &target,
            before: change["from"].clone(),
            after: change["to"].clone(),
            detail,
        },
    )
    .await?;
    Ok(())
}

fn brief(value: &Value) -> String {
    match value {
        Value::Null => "无记录".into(),
        Value::String(text) => text.clone(),
        // A route is an order of names.
        Value::Array(names) if !names.is_empty() && names.iter().all(Value::is_string) => {
            names.iter().map(brief).collect::<Vec<_>>().join(" ")
        }
        other => other.to_string(),
    }
}

/// The recorded changes and the receipts of other clients, newest first. An administrator sees
/// everybody's, anyone else their own.
pub(super) async fn list(conn: &mut SqliteConnection, who: &Caller, rest: &str) -> Result<String> {
    let (first, after) = word(rest);
    let (family, page) = if first.is_empty() || first.parse::<i64>().is_ok() {
        ("", first)
    } else {
        (first, after)
    };
    let page = match page {
        "" => 1,
        page => page
            .parse::<i64>()
            .ok()
            .filter(|n| (1..=1_000_000).contains(n))
            .ok_or_else(|| said("页码必须是正整数。"))?,
    };
    let rows = sqlx::query(
        "WITH receipts AS (SELECT json_extract(m.value,'$.request_id') AS request,json_extract(m.value,'$.method') AS method,
           json_extract(m.value,'$.status') AS status,json_extract(m.value,'$.created_at') AS at,json_extract(m.value,'$.principal') AS principal
          FROM core_meta m WHERE m.key LIKE 'control-receipt:%')
         SELECT r.request,r.method AS what,r.status,r.at,c.id AS number,c.before,c.after,c.target
          FROM receipts r JOIN persons p ON 'person:'||p.id=r.principal
          LEFT JOIN chat_changes c ON json_extract(c.detail,'$.request')=r.request
          WHERE (?1 OR coalesce(p.current_root,p.id)=?2) AND (?3='' OR r.method LIKE ?3||'.%')
         UNION ALL
         SELECT NULL,c.command,NULL,strftime('%Y-%m-%dT%H:%M:%SZ',c.at,'unixepoch'),c.id,c.before,c.after,c.target
          FROM chat_changes c JOIN persons p ON p.id=c.actor
          WHERE (?1 OR coalesce(p.current_root,p.id)=?2) AND (?3='' OR c.command LIKE ?3||' %')
           AND NOT EXISTS(SELECT 1 FROM receipts r WHERE r.request=json_extract(c.detail,'$.request'))
         ORDER BY 4 DESC,5 DESC,1 LIMIT ?4 OFFSET ?5",
    )
    .bind(who.admin)
    .bind(&who.root)
    .bind(family)
    .bind(PAGE + 1)
    .bind((page - 1) * PAGE)
    .fetch_all(conn)
    .await?;
    if rows.is_empty() {
        return Ok("没有改动记录。".into());
    }
    let mut lines = Vec::new();
    for row in rows.iter().take(PAGE as usize) {
        let what: &str = row.try_get("what")?;
        let at: &str = row.try_get("at")?;
        let number: Option<i64> = row.try_get("number")?;
        let number = number.map(|n| format!("编号 {n}"));
        let changed = || -> Result<String> {
            let value = |name: &str| -> Result<String> {
                Ok(brief(&serde_json::from_str(row.try_get(name)?)?))
            };
            Ok(format!(
                "{} {} → {}",
                row.try_get::<&str, _>("target")?,
                value("before")?,
                value("after")?
            ))
        };
        lines.push(match row.try_get::<Option<&str>, _>("request")? {
            Some(request) => {
                let status: &str = row.try_get("status")?;
                let number = match number {
                    Some(number) => format!(" · {number} · {}", changed()?),
                    None => String::new(),
                };
                format!("{request} · {what} · {status} · {at}{number}")
            }
            None => format!(
                "{} · {what} · {} · {at}",
                number.unwrap_or_default(),
                changed()?
            ),
        });
    }
    if rows.len() > PAGE as usize {
        let family = if family.is_empty() {
            String::new()
        } else {
            format!("{family} ")
        };
        lines.push(format!("下一页：changes {family}{}", page + 1));
    }
    Ok(lines.join("\n"))
}

/// The command that takes one change back, and what the change left, which it is written against.
pub(super) struct Reverse {
    pub line: String,
    /// What the write compares.
    pub still: Still,
}
type Still = Vec<Seen>;
impl Reverse {
    fn line(line: String) -> Self {
        Self {
            line,
            still: Still::new(),
        }
    }
    fn after(line: String, method: &str, args: Value, left: Value) -> Self {
        let fields: Vec<&str> = left
            .as_object()
            .into_iter()
            .flat_map(|fields| fields.keys().map(String::as_str))
            .collect();
        Self {
            line,
            still: vec![Seen::of(method, args, &left, &fields)],
        }
    }
}

fn never(number: i64, why: &str) -> super::Failure {
    said(format!("第 {number} 项{why}，不能撤回。"))
}
pub(super) fn conflict(why: &str) -> super::Failure {
    said(format!("操作未完成：version_conflict。{why}"))
}

async fn newer(conn: &mut SqliteConnection, row: &SqliteRow, family: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM chat_changes WHERE id>? AND target=? AND command LIKE ?||' %')",
    )
    .bind(row.try_get::<i64, _>("id")?)
    .bind(row.try_get::<&str, _>("target")?)
    .bind(family)
    .fetch_one(conn)
    .await?)
}

/// What an earlier run of this same request did, so that a repeat never takes a second change back.
pub(super) async fn done(conn: &mut SqliteConnection, who: &Caller) -> Result<Option<String>> {
    let row = sqlx::query("SELECT target,before,after FROM chat_changes WHERE source=?")
        .bind(who.source())
        .fetch_optional(conn)
        .await?;
    row.map(|row| {
        let value = |name: &str| -> Result<String> {
            Ok(brief(&serde_json::from_str(row.try_get(name)?)?))
        };
        Ok(format!(
            "已撤回 {}：{} → {}。没有重复执行。",
            row.try_get::<&str, _>("target")?,
            value("before")?,
            value("after")?
        ))
    })
    .transpose()
}

pub(super) async fn reverse(
    conn: &mut SqliteConnection,
    who: &Caller,
    asked: &str,
) -> Result<Reverse> {
    let number: Option<i64> = if asked.is_empty() {
        None
    } else {
        let number = asked.parse().ok().filter(|n| *n > 0);
        Some(number.ok_or_else(|| said("用法：undo [编号]，编号见 changes。"))?)
    };
    let row = sqlx::query(
        "SELECT c.*,coalesce(p.current_root,p.id) AS root FROM chat_changes c JOIN persons p ON p.id=c.actor
         WHERE (?1 IS NULL AND coalesce(p.current_root,p.id)=?2) OR c.id=?1 ORDER BY c.id DESC LIMIT 1",
    )
    .bind(number)
    .bind(&who.root)
    .fetch_optional(&mut *conn)
    .await?;
    let Some(row) = row else {
        return Err(if number.is_some() && !who.admin {
            others()
        } else {
            said("没有找到可撤回的修改。")
        });
    };
    if row.try_get::<&str, _>("root")? != who.root && !who.admin {
        return Err(others());
    }
    let id: i64 = row.try_get("id")?;
    let command: &str = row.try_get("command")?;
    let target: &str = row.try_get("target")?;
    let before: Value = serde_json::from_str(row.try_get("before")?)?;
    let after: Value = serde_json::from_str(row.try_get("after")?)?;
    let detail: Value = serde_json::from_str(row.try_get("detail")?)?;
    let family = word(command).0;
    if family == "config" {
        return Ok(Reverse::line(format!("config rollback {id}")));
    }
    if family == "model" && !detail["model"].is_null() {
        let later: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM chat_changes WHERE id>? AND command LIKE 'model %')",
        )
        .bind(id)
        .fetch_one(conn)
        .await?;
        if later {
            return Err(conflict("模型配置后来又改过，没有覆盖。"));
        }
        return Ok(Reverse::line(format!("model rollback {id}")));
    }
    let reverse = match command {
        "person disable" => {
            if before != true || after != false {
                return Err(never(id, "没有从启用转为停用的记录"));
            }
            Reverse::after(
                format!("person enable {target}"),
                "person.get",
                json!({"id":target}),
                json!({"revision":detail["revision"]}),
            )
        }
        "binding attach" => {
            if detail["new"] != true {
                return Err(never(id, "没有新增绑定的记录，不能解除已有绑定"));
            }
            Reverse::after(
                format!("binding unbind {target}"),
                "binding.get",
                json!({"id":target}),
                json!({"current_person_id":detail["person"],"revision":detail["revision"]}),
            )
        }
        "memory profile lock" | "memory profile unlock" | "memory profile rollback" => {
            let (person, audience) = word(target);
            let scope = if person == who.root {
                audience.to_owned()
            } else {
                format!("user {person} {audience}")
            };
            if newer(conn, &row, "memory profile").await? {
                return Err(conflict("画像已经更新，没有覆盖。"));
            }
            let line = if command.ends_with("rollback") {
                let line = format!("memory profile rollback {scope} {before}");
                if detail["was_locked"] != true {
                    return Err(said(format!(
                        "回滚会锁定画像，不能一步恢复原来的解锁状态。请私聊依次执行 {line} 和 memory profile unlock {scope}。"
                    )));
                }
                line
            } else if before == after {
                return Err(said("画像版本和锁定状态没有改变，无需撤回。"));
            } else {
                let back = if before == true { "lock" } else { "unlock" };
                format!("memory profile {back} {scope}")
            };
            Reverse::after(
                line,
                "memory.profile.show",
                json!({"person_id":person,"audience":audience}),
                json!({"version":detail["version"],"locked":detail["locked"]}),
            )
        }
        "route set" => {
            let previous = before["binding_id"].as_str();
            let Some(previous) = previous.filter(|old| after["binding_id"] != *old) else {
                return Err(said("没有可恢复的原联系账号，不能撤回。"));
            };
            let now: Option<(String, i64)> = sqlx::query_as(
                "SELECT e.actor_stage,v.revision FROM proactive_routes r JOIN proactive_versions v ON v.person=r.person
                 JOIN entries e ON e.id=r.entry WHERE r.person=?",
            )
            .bind(target)
            .fetch_optional(conn)
            .await?;
            if now.is_none_or(|now| {
                json!([now.0, now.1]) != json!([after["binding_id"], after["revision"]])
            }) {
                return Err(conflict("主动联系账号已更新，没有覆盖。"));
            }
            Reverse::line(format!("route set {previous} {target}"))
        }
        "automation pause" | "automation resume" => {
            let status: Option<String> =
                sqlx::query_scalar("SELECT status FROM schedules WHERE id=?")
                    .bind(target.parse::<i64>()?)
                    .fetch_optional(&mut *conn)
                    .await?;
            if newer(conn, &row, "automation").await? || after != json!(status) {
                return Err(conflict("这项后来又改过，没有覆盖。"));
            }
            let back = if command.ends_with("pause") {
                "resume"
            } else {
                "pause"
            };
            Reverse::line(format!("automation {back} {target}"))
        }
        "share grant" | "share revoke" | "computer grant" | "computer revoke" => {
            grant(conn, family, command.ends_with("grant"), target).await?
        }
        _ => {
            return Err(never(
                id,
                match command {
                    "person create" => "删除人物需本人另行确认",
                    "person grant" | "person revoke" => {
                        "管理员授权需另行确认，不能按现状推断原资格"
                    }
                    "person merge" => "人物已经合并，历史归属不能拆分",
                    "person forget" => "人物资料已经删除",
                    "binding transfer" => "转回账号需要重新确认归属",
                    "presence transfer" => "转移前的机器人账号归属已结束",
                    "model delete" => "模型配置已经删除",
                    "device revoke" => "已撤销的设备需要重新配对",
                    _ => "原回执没有可恢复的原值或反向操作",
                },
            ));
        }
    };
    Ok(reverse)
}

/// A grant is taken back by its revocation, and a revocation by the same grant again, unless the same was
/// granted once more since, whatever became of that.
pub(super) async fn grant(
    conn: &mut SqliteConnection,
    family: &str,
    granted: bool,
    id: &str,
) -> Result<Reverse> {
    let (table, resource) = if family == "share" {
        ("agent_shares", "instance")
    } else {
        ("personal_computer_grants", "device")
    };
    let row = sqlx::query(&format!(
        "SELECT g.{resource} AS resource,g.grantee,g.label,g.revoked,EXISTS(SELECT 1 FROM {table} n
          JOIN persons a ON a.id=n.grantee JOIN persons b ON b.id=g.grantee
          WHERE n.{resource}=g.{resource} AND n.rowid>g.rowid
           AND coalesce(a.current_root,a.id)=coalesce(b.current_root,b.id)) AS again
         FROM {table} g WHERE g.id=?"
    ))
    .bind(id)
    .fetch_optional(conn)
    .await?
    .ok_or("not_found")?;
    let revoked = row.try_get::<Option<i64>, _>("revoked")?.is_some();
    if granted {
        if revoked {
            return Err(conflict("这份授权已收回。"));
        }
        return Ok(Reverse::line(format!("{family} revoke {id}")));
    }
    if row.try_get("again")? {
        return Err(conflict("这项后来已有新的授权，没有重复授权。"));
    }
    Ok(Reverse::line(format!(
        "{family} grant {} {} {}",
        row.try_get::<&str, _>("resource")?,
        row.try_get::<&str, _>("grantee")?,
        row.try_get::<&str, _>("label")?
    )))
}
