//! `/ai admin config`: the settings of Yuki 4.2.1, stored here and read by `crate::settings`.
use super::{Caller, catalog::word, changes, others, said};
use crate::{
    Result,
    settings::stored::{self, Mode, Spec, Stored},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

const CATEGORIES: [(&str, &str); 20] = [
    ("agent", "子任务、历史与工具结果"),
    ("app", "服务地址和端口"),
    ("asr", "语音识别"),
    ("automation", "定时任务"),
    ("context", "上下文和压缩"),
    ("conversation", "主动说话和接话"),
    ("database", "数据库"),
    ("diagnostics", "执行记录和模型错误"),
    ("global", "模型并发"),
    ("groups", "启动默认群"),
    ("memory", "记忆"),
    ("plugins", "插件系统"),
    ("rate_limit", "频率限制"),
    ("reply", "回复节奏和条数"),
    ("secret", "密钥（只显示是否已填）"),
    ("storage", "协议存储容量"),
    ("tooling", "工具并发和结果"),
    ("vision", "看图"),
    ("watchdog", "看门狗"),
    ("web", "搜索和网页"),
];

fn applies(mode: Mode) -> &'static str {
    match mode {
        Mode::Hot => "修改后立即生效",
        Mode::FutureOnly => "修改后只影响之后新建的记录或任务",
        Mode::RestartRequired => "修改后需要重启 Bot 才生效",
        Mode::Immutable => "不能在运行中修改，只在部署配置里改",
        Mode::Secret => "不能在聊天里读取或修改，只在部署配置里改",
    }
}

fn scope_name(scope: &str) -> &'static str {
    match scope {
        "group" => "群",
        "user" => "个人",
        _ => "全局",
    }
}

fn scopes(spec: &Spec) -> String {
    let names: Vec<_> = spec.allowed_scopes.iter().map(|s| scope_name(s)).collect();
    names.join("、")
}

fn shown(value: Option<&str>) -> &str {
    match value {
        None => "默认",
        Some("") => "空",
        Some(value) => value,
    }
}

fn current(found: &stored::Effective) -> String {
    match found.configured {
        Some(true) => "已配置".into(),
        Some(false) => "未配置".into(),
        None => shown(found.value.as_deref()).into(),
    }
}

/// Names that share most of their letter pairs with a word, the closest first.
pub(super) fn near<'a>(asked: &str, names: impl Iterator<Item = &'a str>) -> Vec<&'a str> {
    let pairs = |text: &str| -> Vec<(char, char)> {
        let text = text.to_lowercase();
        text.chars().zip(text.chars().skip(1)).collect()
    };
    let wanted = pairs(asked);
    let mut close: Vec<(usize, &str)> = names
        .filter_map(|name| {
            let mut left = pairs(name);
            let all = left.len() + wanted.len();
            let same = wanted
                .iter()
                .filter(|pair| {
                    left.iter()
                        .position(|other| other == *pair)
                        .map(|at| left.swap_remove(at))
                        .is_some()
                })
                .count();
            let score = (200 * same).checked_div(all)?;
            (score >= 60).then_some((score, name))
        })
        .collect();
    close.sort_by_key(|(score, _)| std::cmp::Reverse(*score));
    close.into_iter().take(5).map(|(_, name)| name).collect()
}

fn find(key: &str) -> Result<&'static Spec> {
    if key.is_empty() {
        return Err(said("要写配置名。用 config search <词> 找。"));
    }
    if let Some(spec) = stored::spec(key) {
        return Ok(spec);
    }
    let asked: String = key.chars().take(60).collect();
    let close = near(key, stored::catalog().iter().map(|s| s.key.as_str()));
    let hint = if close.is_empty() {
        "用 config search <词> 找。".into()
    } else {
        format!("最接近的是：{}。", close.join("、"))
    };
    Err(said(format!("没有“{asked}”这一项。{hint}")))
}

/// The value as its variable is written, or what is wrong with it.
fn convert(spec: &Spec, value: &str) -> std::result::Result<String, String> {
    let value = value.trim();
    match spec.value_type.as_str() {
        "boolean" => match value.to_lowercase().as_str() {
            "true" | "1" | "on" | "yes" | "是" | "开启" | "启用" => Ok("true".into()),
            "false" | "0" | "off" | "no" | "否" | "关闭" | "停用" => Ok("false".into()),
            _ => Err("必须是 true/false、on/off 或开启/关闭".into()),
        },
        "integer" => value
            .parse::<i64>()
            .map(|n| n.to_string())
            .map_err(|_| "必须是整数".into()),
        "number" => value
            .parse::<f64>()
            .map_err(|_| "必须是数字".to_owned())
            .and_then(|n| {
                if n.is_finite() {
                    Ok(format!("{n:?}"))
                } else {
                    Err("必须是有限数字".into())
                }
            }),
        "enum" => spec
            .choices
            .iter()
            .find(|choice| choice.eq_ignore_ascii_case(value))
            .cloned()
            .ok_or_else(|| format!("必须是以下值之一：{}", spec.choices.join(", "))),
        _ if value.is_empty() => Err("不能为空".into()),
        _ => Ok(value.into()),
    }
}

fn list(category: &str) -> Result<String> {
    let all = stored::catalog();
    if category.is_empty() {
        let mut lines: Vec<String> = CATEGORIES
            .iter()
            .map(|(name, about)| {
                let count = all.iter().filter(|spec| spec.category == *name).count();
                format!("{name}：{about}，{count} 项")
            })
            .collect();
        lines.push(
            "config list <类别>：看该类别的配置项。config search <词>：按名称和说明找。".into(),
        );
        return Ok(lines.join("\n"));
    }
    let mut lines: Vec<String> = all
        .iter()
        .filter(|spec| spec.category == category)
        .map(|spec| {
            let now = current(&stored::effective(spec, None, None));
            format!("{}（{}）= {now}", spec.key, spec.display_name)
        })
        .collect();
    if lines.is_empty() {
        let asked: String = category.chars().take(40).collect();
        let close = near(category, CATEGORIES.iter().map(|(name, _)| *name));
        let hint = if close.is_empty() {
            "用 config list 看全部类别。".into()
        } else {
            format!("最接近的是：{}。", close.join("、"))
        };
        return Err(said(format!("没有“{asked}”这个类别。{hint}")));
    }
    lines.push("config get <配置名>：看说明、可选值和生效方式。".into());
    Ok(lines.join("\n"))
}

fn search(asked: &str) -> Result<String> {
    let words: Vec<String> = asked.split_whitespace().map(str::to_lowercase).collect();
    if words.is_empty() {
        return Err(said("用法：config search <词>"));
    }
    let named = |spec: &Spec| {
        format!(
            "{} {} {}",
            spec.key,
            spec.display_name,
            spec.aliases.join(" ")
        )
        .to_lowercase()
    };
    let holds = |text: &str| words.iter().all(|word| text.contains(word.as_str()));
    let mut hits: Vec<&Spec> = stored::catalog()
        .iter()
        .filter(|spec| {
            holds(&format!(
                "{} {}",
                named(spec),
                spec.description.to_lowercase()
            ))
        })
        .collect();
    hits.sort_by_key(|spec| !holds(&named(spec)));
    if hits.is_empty() {
        let asked: String = asked.chars().take(40).collect();
        return Ok(format!(
            "没有名称或说明含“{asked}”的配置项。用 config list 看全部类别。"
        ));
    }
    let more = hits.len().saturating_sub(20);
    let mut lines: Vec<String> = hits
        .iter()
        .take(20)
        .map(|spec| format!("{}：{}", spec.key, spec.display_name))
        .collect();
    if more > 0 {
        lines.push(format!("还有 {more} 项，多写几个字缩小范围。"));
    }
    lines.push("config get <配置名>：看说明和当前值。".into());
    Ok(lines.join("\n"))
}

/// The scope words after a setting's name and value.
async fn scope(
    conn: &mut SqliteConnection,
    who: &Caller,
    words: &[&str],
) -> Result<(&'static str, String)> {
    match words {
        [] => Ok(("global", String::new())),
        [kind, target] if kind.eq_ignore_ascii_case("group") => {
            if !target.eq_ignore_ascii_case("current") {
                return Err(said("群范围只接受 group current。"));
            }
            let space: Option<String> = sqlx::query_scalar("SELECT space FROM entries WHERE id=?")
                .bind(&who.entry)
                .fetch_one(conn)
                .await?;
            Ok(("group", space.ok_or_else(|| said("当前消息不在群聊中。"))?))
        }
        [kind, target] if kind.eq_ignore_ascii_case("user") => {
            let id = target.to_ascii_lowercase();
            crate::host::personal::credentials::uuid(&id)
                .map_err(|_| said("目标 Person ID 格式错误。"))?;
            let root: String =
                sqlx::query_scalar("SELECT coalesce(current_root,id) FROM persons WHERE id=?")
                    .bind(&id)
                    .fetch_optional(conn)
                    .await?
                    .ok_or("not_found")?;
            Ok(("user", root))
        }
        _ => Err(said("范围只能写 group current 或 user <Person ID>。")),
    }
}

fn get(spec: &Spec, scope: &str, id: &str) -> String {
    let group = (scope == "group").then_some(id);
    let person = (scope == "user").then_some(id);
    let found = stored::effective(spec, group, person);
    let choices = match spec.value_type.as_str() {
        _ if !spec.choices.is_empty() => spec.choices.join("、"),
        "boolean" => "true、false".into(),
        "integer" => "整数".into(),
        "number" => "数字".into(),
        _ => "文字".into(),
    };
    let mut lines = vec![
        format!("{} = {}", spec.key, current(&found)),
        format!("{}：{}", spec.display_name, spec.description),
        format!("来源：{}", found.source),
        format!("可选值：{choices}；范围：{}", scopes(spec)),
        format!("{}。", applies(spec.apply_mode)),
    ];
    if changeable(spec) && !stored::read_here(spec) {
        lines.push(without_effect(spec));
    }
    lines.join("\n")
}

fn changeable(spec: &Spec) -> bool {
    !matches!(spec.apply_mode, Mode::Immutable | Mode::Secret)
}

fn without_effect(spec: &Spec) -> String {
    format!("{} 在这里不起作用，不能修改。", spec.key)
}

async fn value(
    conn: &mut SqliteConnection,
    key: &str,
    scope: &str,
    id: &str,
) -> Result<Option<String>> {
    Ok(sqlx::query_scalar(
        "SELECT value FROM config_overrides WHERE key=? AND scope=? AND scope_id=?",
    )
    .bind(key)
    .bind(scope)
    .bind(id)
    .fetch_optional(conn)
    .await?)
}

/// Store a value, or take the stored one back, and say what changed. The caller has checked that
/// the sender may.
async fn change(
    conn: &mut SqliteConnection,
    who: &Caller,
    prefix: &str,
    command: &str,
    spec: &Spec,
    (scope, id): (&str, &str),
    to: Option<String>,
) -> Result<String> {
    if spec.apply_mode == Mode::Secret {
        return Err(said(format!(
            "{} 是密钥，{}。",
            spec.key,
            applies(spec.apply_mode)
        )));
    }
    if spec.apply_mode == Mode::Immutable {
        return Err(said(format!("{} {}。", spec.key, applies(spec.apply_mode))));
    }
    if !spec.allowed_scopes.iter().any(|allowed| allowed == scope) {
        return Err(said(format!("{} 只能按{}设置。", spec.key, scopes(spec))));
    }
    let before = value(conn, &spec.key, scope, id).await?;
    if let Some(value) = &to {
        if !stored::read_here(spec) {
            return Err(said(without_effect(spec)));
        }
        let changed = Stored {
            key: spec.key.clone(),
            scope: scope.into(),
            scope_id: id.into(),
            value: value.clone(),
        };
        let mut next = stored::rows(conn).await?;
        next.retain(|row| {
            (&row.key, row.scope.as_str(), row.scope_id.as_str()) != (&changed.key, scope, id)
        });
        next.push(changed.clone());
        if let Some(why) = stored::objection(spec, &next, &changed) {
            return Err(said(format!("{} 没有修改：{why}。", spec.key)));
        }
        sqlx::query(
            "INSERT INTO config_overrides VALUES(?,?,?,?) ON CONFLICT(key,scope,scope_id)
             DO UPDATE SET value=excluded.value",
        )
        .bind(&spec.key)
        .bind(scope)
        .bind(id)
        .bind(value)
        .execute(&mut *conn)
        .await?;
    } else {
        if before.is_none() {
            return Err(said("操作未完成：not_found。当前作用域没有数据库覆盖值。"));
        }
        sqlx::query("DELETE FROM config_overrides WHERE key=? AND scope=? AND scope_id=?")
            .bind(&spec.key)
            .bind(scope)
            .bind(id)
            .execute(&mut *conn)
            .await?;
    }
    let version: i64 = sqlx::query_scalar(
        "INSERT INTO config_versions VALUES(?,?,?,1) ON CONFLICT(key,scope,scope_id)
         DO UPDATE SET version=config_versions.version+1 RETURNING version",
    )
    .bind(&spec.key)
    .bind(scope)
    .bind(id)
    .fetch_one(&mut *conn)
    .await?;
    let number = changes::record(
        conn,
        who,
        &changes::Record {
            command,
            target: &spec.key,
            before: json!(before),
            after: json!(to),
            detail: json!({"scope":scope,"scope_id":id,"version":version}),
        },
    )
    .await?;
    let suffix = match spec.apply_mode {
        Mode::RestartRequired if stored::differs(spec, to.as_deref()) => "，需要重启 Bot 后生效",
        Mode::RestartRequired => "，有效值未变化，无需重启",
        Mode::FutureOnly => "，只影响之后新建的记录或任务",
        _ => "，已立即生效",
    };
    Ok(format!(
        "配置 {} 已处理：{} → {}{suffix}。变更编号：{number}。撤回：{prefix}config rollback {number}",
        spec.key,
        shown(before.as_deref()),
        shown(to.as_deref())
    ))
}

async fn history(conn: &mut SqliteConnection, key: &str) -> Result<String> {
    let key = if key.is_empty() {
        ""
    } else {
        find(key)?.key.as_str()
    };
    let rows = sqlx::query(
        "SELECT id,target,before,after,json_extract(detail,'$.scope') AS scope,at FROM chat_changes
         WHERE command LIKE 'config %' AND (?1='' OR target=?1) ORDER BY id DESC LIMIT 20",
    )
    .bind(key)
    .fetch_all(conn)
    .await?;
    if rows.is_empty() {
        return Ok("暂无配置修改记录。".into());
    }
    let mut lines = Vec::new();
    for row in rows {
        let value = |name: &str| -> Result<String> {
            let value: Option<String> = serde_json::from_str(row.try_get(name)?)?;
            Ok(shown(value.as_deref()).into())
        };
        let scope: &str = row.try_get("scope")?;
        lines.push(format!(
            "{}. {} {}：{} → {}{}",
            row.try_get::<i64, _>("id")?,
            changes::time(row.try_get("at")?)?,
            row.try_get::<&str, _>("target")?,
            value("before")?,
            value("after")?,
            if scope == "global" {
                String::new()
            } else {
                format!("（{}）", scope_name(scope))
            }
        ));
    }
    Ok(lines.join("\n"))
}

pub(super) async fn rollback(
    conn: &mut SqliteConnection,
    who: &Caller,
    prefix: &str,
    number: &str,
) -> Result<String> {
    let number: i64 = number.parse().map_err(|_| said("变更编号是数字。"))?;
    let row = sqlx::query(
        "SELECT c.target,c.before,c.detail,coalesce(p.current_root,p.id) AS root FROM chat_changes c
         JOIN persons p ON p.id=c.actor WHERE c.id=? AND c.command IN('config set','config unset')",
    )
    .bind(number)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or_else(|| said("该变更不存在或不属于可恢复的配置修改。"))?;
    if row.try_get::<&str, _>("root")? != who.root {
        return Err(said("只能恢复当前管理员本人执行的配置修改。"));
    }
    let spec = find(row.try_get("target")?)?;
    let detail: Value = serde_json::from_str(row.try_get("detail")?)?;
    let scope = detail["scope"].as_str().ok_or("state_mismatch")?;
    let id = detail["scope_id"].as_str().ok_or("state_mismatch")?;
    // Who changed it later may be forgotten, with their change. The count is not.
    let now: Option<i64> = sqlx::query_scalar(
        "SELECT version FROM config_versions WHERE key=? AND scope=? AND scope_id=?",
    )
    .bind(&spec.key)
    .bind(scope)
    .bind(id)
    .fetch_optional(&mut *conn)
    .await?;
    if now.is_none() || now != detail["version"].as_i64() {
        return Err(said("该作用域之后已有其他修改，拒绝覆盖较新的值。"));
    }
    let before: Option<String> = serde_json::from_str(row.try_get("before")?)?;
    change(
        conn,
        who,
        prefix,
        "config rollback",
        spec,
        (scope, id),
        before,
    )
    .await
}

pub(super) async fn run(
    conn: &mut SqliteConnection,
    who: &Caller,
    prefix: &str,
    name: &str,
    rest: &str,
) -> Result<String> {
    match name {
        "list" => return list(&rest.to_lowercase()),
        "search" => return search(rest),
        "history" => return history(conn, word(rest).0).await,
        "rollback" => return rollback(conn, who, prefix, rest).await,
        _ => {}
    }
    let mut words: Vec<&str> = rest.split_whitespace().collect();
    let spec = find(if words.is_empty() {
        ""
    } else {
        words.remove(0)
    })?;
    let given = (name == "set" && !words.is_empty()).then(|| words.remove(0));
    if name == "set" && given.is_none() {
        return Err(said(
            "用法：config set <配置名> <值> [group current|user <Person ID>]",
        ));
    }
    let (scope, id) = scope(conn, who, &words).await?;
    if name == "get" {
        if scope == "user" && id != who.root && !who.admin {
            return Err(others());
        }
        return Ok(get(spec, scope, &id));
    }
    // A protected setting is refused before its value is looked at.
    let to = given
        .filter(|_| changeable(spec))
        .map(|value| convert(spec, value).map_err(|why| said(format!("{} 的值{why}。", spec.key))))
        .transpose()?;
    let command = if name == "set" {
        "config set"
    } else {
        "config unset"
    };
    change(conn, who, prefix, command, spec, (scope, &id), to).await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn values_are_read_as_upstream_reads_them() {
        let read = |key: &str, value: &str| convert(stored::spec(key).unwrap(), value);
        assert_eq!(read("automation.enabled", "关闭").unwrap(), "false");
        assert!(read("automation.enabled", "maybe").is_err());
        assert_eq!(read("tooling.max_parallel_calls", "4").unwrap(), "4");
        assert!(read("tooling.max_parallel_calls", "4.5").is_err());
        assert_eq!(read("reply.delay_min_seconds", "2").unwrap(), "2.0");
        assert!(read("reply.delay_min_seconds", "nan").is_err());
    }

    #[test]
    fn a_misspelled_name_is_answered_with_the_nearest() {
        let close = near(
            "reply.delay_min_second",
            stored::catalog().iter().map(|s| s.key.as_str()),
        );
        assert_eq!(close.first(), Some(&"reply.delay_min_seconds"));
        assert!(near("zzzz", stored::catalog().iter().map(|s| s.key.as_str())).is_empty());
    }

    #[test]
    fn every_category_has_its_name() {
        for spec in stored::catalog() {
            assert!(
                CATEGORIES.iter().any(|(name, _)| *name == spec.category),
                "{}",
                spec.category
            );
        }
    }
}
