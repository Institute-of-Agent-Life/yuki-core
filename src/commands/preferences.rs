//! `preference`: how a person wants to be addressed and spoken to. The self path names nobody; another
//! person is named only on the administrator's path.
use super::{Caller, Found, catalog::word, skills::Asker};
use crate::{
    Result,
    memory::preferences::{self, Call},
    tools::contract::Refusal,
};
use sqlx::SqliteConnection;

fn refused(code: &str, message: impl Into<String>) -> super::Failure {
    Refusal::new(code, message).into()
}

/// The person `user <Person ID>` names, and what is left. `None` is the asker.
fn target(rest: &str) -> (Option<&str>, &str) {
    let (first, after) = word(rest);
    if first.eq_ignore_ascii_case("user") && !after.is_empty() {
        let (id, rest) = word(after);
        return (Some(id), rest);
    }
    (None, rest)
}

/// A typed command, in the transaction that stores its reply.
pub(super) async fn chat(
    conn: &mut SqliteConnection,
    who: &Caller,
    found: &Found,
    prefix: &'static str,
) -> Result<String> {
    let asker = Asker::typed(conn, who, prefix).await?;
    let op = format!("chat-command:{}", who.event);
    run(conn, &asker, &who.execution, &op, found).await
}

/// `exec` and `op` name the turn and the operation the change is recorded under.
pub(super) async fn run(
    conn: &mut SqliteConnection,
    who: &Asker,
    exec: &str,
    op: &str,
    found: &Found,
) -> Result<String> {
    let (named, rest) = target(&found.rest);
    if named.is_some() && (!who.admin || who.prefix == super::SELF) {
        return Err(refused(
            "superuser_required",
            "别人的记忆和偏好使用 /ai admin memory 或 /ai admin preference。",
        ));
    }
    let own = who
        .root
        .as_deref()
        .ok_or_else(|| refused("own_message_required", "没有找到当前 Person。"))?;
    let usage = |message: &str| {
        let usage = super::catalog::usage(who.prefix, found.family, found.command);
        refused("usage", format!("{message}\n{usage}").trim())
    };
    let person = match named {
        None => own.to_owned(),
        Some(id) if crate::host::personal::credentials::uuid(&id.to_lowercase()).is_err() => {
            return Err(usage("目标 Person ID 格式错误。"));
        }
        Some(id) => sqlx::query_scalar(
            "SELECT coalesce(current_root,id) FROM persons WHERE id=?
              AND NOT EXISTS(SELECT 1 FROM forgotten_people f WHERE f.person=persons.id)",
        )
        .bind(id.to_lowercase())
        .fetch_optional(&mut *conn)
        .await?
        .ok_or_else(|| refused("not_done", "没有找到该 Person。"))?,
    };
    let saved = preferences::list(conn, &person).await?;
    if found.command.name == "list" {
        if saved.is_empty() {
            return Ok(format!("Person {person} 暂无交互偏好。"));
        }
        return Ok(saved
            .iter()
            .map(|(key, value)| format!("{key} = {value}"))
            .collect::<Vec<_>>()
            .join("\n"));
    }
    let set = found.command.name == "set";
    let (key, value) = word(rest);
    let value = value.split_whitespace().collect::<Vec<_>>().join(" ");
    if key.is_empty() || set == value.is_empty() {
        return Err(usage(""));
    }
    let before = saved
        .iter()
        .find(|(have, _)| have == key)
        .map(|(_, value)| value.as_str());
    let other = if person == own {
        String::new()
    } else {
        format!("user {person} ")
    };
    let undo = match before {
        None => format!("撤回：{}preference delete {other}{key}", who.prefix),
        Some(before) => format!("撤回：{}preference set {other}{key} {before}", who.prefix),
    };
    let call = Call {
        exec,
        actor: &who.actor,
        op,
        target: &person,
    };
    // What it was is private, and a group reads the reply.
    const GROUP: &str = "已立即生效。原来的值只在私聊里显示。";
    if set {
        preferences::set(conn, &call, key, &value).await?;
        return Ok(if who.private {
            format!(
                "偏好 {key} 已设置：{} → {value}，已立即生效。{undo}",
                before.unwrap_or("无")
            )
        } else {
            format!("偏好 {key} 已设置，{GROUP}")
        });
    }
    if !preferences::delete(conn, &call, key).await? {
        return Ok("没有找到该偏好。".into());
    }
    Ok(if who.private {
        format!(
            "偏好已删除：{key} {} → 无，已立即生效。{undo}",
            before.unwrap_or("无")
        )
    } else {
        format!("偏好 {key} 已删除，{GROUP}")
    })
}

#[cfg(test)]
mod tests {
    #[test]
    fn another_person_is_named_only_by_the_word_user() {
        assert_eq!(
            super::target("user abc language"),
            (Some("abc"), "language")
        );
        assert_eq!(super::target("USER abc"), (Some("abc"), ""));
        assert_eq!(super::target("user"), (None, "user"));
        assert_eq!(super::target("language 中文"), (None, "language 中文"));
    }
}
