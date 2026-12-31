//! What runs beside the conversation: her own environment, recent failures, undelivered notices and
//! the handbook.
use super::{
    PAGE,
    catalog::word,
    changes,
    run::{Call, need, pretty},
    said, settings, unavailable,
};
use crate::{Result, host::personal::devices_api, skills::lookup};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::Row;
use std::sync::LazyLock;

/// Upstream's handbook at 4.2.1, its change log already folded into its page.
#[derive(Deserialize)]
struct Page {
    name: String,
    kind: String,
    summary: String,
    keywords: Vec<String>,
    body: String,
}
static PAGES: LazyLock<Vec<Page>> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../protocol/admin/handbook.json")).expect("the handbook")
});

const CLOSING: &str = "manual <页名>：看全文。search <词>：直接找到相关的一段。";
/// The longest directory that is shown whole.
const DIRECTORY: usize = 3000;

pub(super) fn manual(asked: &str) -> Result<String> {
    let name = asked.trim().to_lowercase();
    let listed = |kind: &str, title: &str| {
        let lines = PAGES.iter().filter(|page| page.kind == kind);
        let lines = lines.map(|page| format!("{}：{}", page.name, page.summary));
        std::iter::once(title.to_owned())
            .chain(lines)
            .collect::<Vec<_>>()
            .join("\n")
    };
    let features = listed("feature", "【功能】");
    let architecture = listed("architecture", "【架构】");
    match name.as_str() {
        "feature" => return Ok(format!("{features}\n{CLOSING}")),
        "architecture" => return Ok(format!("{architecture}\n{CLOSING}")),
        "" => {
            let whole = format!("{features}\n{architecture}\n{CLOSING}");
            return Ok(if whole.chars().count() <= DIRECTORY {
                whole
            } else {
                format!("{features}\n【架构】manual architecture：看架构部分的目录。\n{CLOSING}")
            });
        }
        _ => {}
    }
    if let Some(page) = PAGES.iter().find(|page| page.name == name) {
        return Ok(format!("{}：{}\n\n{}", page.name, page.summary, page.body));
    }
    let close = settings::near(&name, PAGES.iter().map(|page| page.name.as_str()));
    let hint = if close.is_empty() {
        String::new()
    } else {
        format!("最接近的是：{}。", close.join("、"))
    };
    let shown: String = name.chars().take(60).collect();
    Err(said(format!(
        "手册里没有“{shown}”这一页。{hint}用 search <词> 按意思找，或用 manual 看目录。"
    )))
}

/// The handbook pages that share the most with the words, each with how to read it.
pub(super) fn pages(asked: &str) -> Vec<String> {
    let entries = PAGES
        .iter()
        .map(|page| {
            let words = page.keywords.join(" ");
            lookup::entry(&page.name, &words, page.summary.clone(), &page.body)
        })
        .collect();
    lookup::rank(&lookup::pieces(asked), entries)
        .iter()
        .take(3)
        .map(|page| format!("【手册】{}：manual {}", page.summary, page.name))
        .collect()
}

/// Everyone may see how it is; the rest is an administrator's alone.
fn right(method: &str) -> &'static str {
    if method == "environment_status" {
        "control.health.read"
    } else {
        "control.system.read"
    }
}

async fn manager(call: &Call<'_>, method: &str, args: Value) -> Result<Value> {
    if !devices_api::managed() {
        return Err(said("这个部署没有配置电脑环境的管理程序。"));
    }
    call.may(right(method)).await?;
    // Keyed to the command, so that a second run of it is the same request to the Manager.
    let result = devices_api::rpc(method, args, &call.who.request()).await?;
    call.may(right(method)).await?;
    match result["error"].as_str() {
        Some("sandbox_unavailable" | "invalid_response") => Err(said(
            "环境管理程序没有回应，请稍后用 environment 查看状态。",
        )),
        Some(_) => Err(said("环境没有完成请求，请用 environment 查看状态。")),
        None => Ok(result),
    }
}

pub(super) async fn restore_impact(call: &Call<'_>, rest: &str) -> Result<String> {
    let id = need(rest, "快照 ID")?;
    let status = manager(call, "environment_status", json!({})).await?;
    let ready = status["snapshots"].as_array().is_some_and(|all| {
        all.iter().any(|snapshot| {
            snapshot["id"] == id && snapshot["state"].as_str().unwrap_or("ready") == "ready"
        })
    });
    if !ready {
        return Err(said("没有找到这份可还原的快照。"));
    }
    Ok(format!(
        "还原到快照 {id}，快照之后的文件改动会丢，正在运行的命令会中断。"
    ))
}

pub(super) async fn environment(call: &Call<'_>, name: &str, rest: &str) -> Result<String> {
    if matches!(name, "snapshot" | "restore") {
        let mut args = json!({"actor":{"person_id":call.who.root}});
        args[if name == "restore" {
            "snapshot_id"
        } else {
            "note"
        }] = json!(rest);
        let result = manager(call, &format!("environment_{name}"), args).await?;
        let item = &result[name];
        let id = item[if name == "restore" {
            "snapshot_id"
        } else {
            "id"
        }]
        .as_str()
        .ok_or("state_mismatch")?;
        let state = item["state"].as_str().ok_or("state_mismatch")?;
        if state == "failed" {
            return Err(said(format!(
                "环境操作未完成，请用 environment 查看 {id} 的状态。"
            )));
        }
        let label = if name == "restore" {
            "还原"
        } else {
            "快照"
        };
        return Ok(format!("{label} {id} · {state}，用 environment 查看进度。"));
    }
    if !rest.is_empty() {
        return Err(said("用法：environment 或 environment snapshots"));
    }
    let status = manager(call, "environment_status", json!({})).await?;
    if name == "snapshots" {
        let lines: Vec<String> = status["snapshots"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|snapshot| {
                let state = snapshot["state"].as_str().unwrap_or("未知");
                Some(format!("{} · {state}", snapshot["id"].as_str()?))
            })
            .collect();
        return Ok(if lines.is_empty() {
            "没有快照。".into()
        } else {
            lines.join("\n")
        });
    }
    let known = |value: &Value| match value {
        Value::Null => "未知".to_owned(),
        value => value.to_string(),
    };
    let last = &status["last_restore"];
    let restored = match (last["snapshot_id"].as_str(), last["state"].as_str()) {
        (Some(id), Some(state)) => format!("{id} {state}"),
        _ => "无".into(),
    };
    Ok(format!(
        "环境{}，运行中 {} 条命令。限额 CPU {}，内存 {} MiB。上次还原 {restored}。",
        if status["ready"] == true {
            "可用"
        } else {
            "未就绪"
        },
        status["active_runs"].as_array().map_or(0, Vec::len),
        known(&status["limits"]["cpus"]),
        known(&status["limits"]["memory_mib"]),
    ))
}

/// Failures of the last hours by kind, number and category, never what they carried.
pub(super) async fn logs(call: &Call<'_>, rest: &str) -> Result<String> {
    let usage = || said("用法：logs [小时] [页]");
    let words: Vec<&str> = rest.split_whitespace().collect();
    let number = |at: usize, unset: i64, most: i64| -> Result<i64> {
        match words.get(at) {
            None => Ok(unset),
            Some(text) => text
                .parse()
                .ok()
                .filter(|n| (1..=most).contains(n))
                .ok_or_else(usage),
        }
    };
    if words.len() > 2 {
        return Err(usage());
    }
    let (hours, page) = (number(0, 24, 1_000_000)?, number(1, 1, 1_000_000)?);
    let since = crate::host::personal::credentials::now()? - hours * 3600;
    let rows = sqlx::query(
        "SELECT unixepoch(coalesce(a.received_at,a.dispatched_at)) AS at,
           '模型 '||coalesce(nullif(d.profile_id,''),d.model,'')||' '||coalesce(a.refusal,'HTTP '||a.status_code,a.state) AS what
          FROM model_attempts a LEFT JOIN model_usage_dimensions d ON d.logical=a.logical
          WHERE a.state IN('rejected','unknown') AND unixepoch(coalesce(a.received_at,a.dispatched_at))>=?1
         UNION ALL SELECT o.planned_utc/1000,'定时任务 #'||o.schedule||' '||coalesce(o.diagnostic,o.status)
          FROM schedule_occurrences o WHERE o.status IN('failed','blocked') AND o.planned_utc/1000>=?1
         UNION ALL SELECT unixepoch(json_extract(m.value,'$.created_at')),
           '管理操作 '||json_extract(m.value,'$.method')||' '||coalesce(json_extract(m.value,'$.error_category'),'失败')
          FROM core_meta m WHERE m.key LIKE 'control-receipt:%' AND json_extract(m.value,'$.status')='failed'
           AND unixepoch(json_extract(m.value,'$.created_at'))>=?1
         UNION ALL SELECT w.updated/1000,'任务 '||w.id||' 失败' FROM work_nodes w
          WHERE w.status='failed' AND w.updated/1000>=?1
         ORDER BY 1 DESC,2 LIMIT ?2 OFFSET ?3",
    )
    .bind(since)
    .bind(PAGE + 1)
    .bind((page - 1) * PAGE)
    .fetch_all(call.store.readers())
    .await?;
    let reported: Option<String> =
        sqlx::query_scalar("SELECT category FROM watchdog_reports ORDER BY rowid DESC LIMIT 1")
            .fetch_optional(call.store.readers())
            .await?;
    let mut lines = vec![format!(
        "看门狗最近报告的错误：{}",
        reported.as_deref().unwrap_or("无记录")
    )];
    for row in rows.iter().take(PAGE as usize) {
        lines.push(format!(
            "{} {}",
            changes::time(row.try_get("at")?)?,
            row.try_get::<&str, _>("what")?
        ));
    }
    if rows.is_empty() {
        lines.push("没有错误记录。".into());
    } else if rows.len() > PAGE as usize {
        lines.push(format!(
            "下一页：{}",
            call.undo(format!("logs {hours} {}", page + 1))
        ));
    }
    Ok(lines.join("\n"))
}

/// Notices of one plugin that did not go out, or whose outcome is unknown.
pub(super) async fn outbox(call: &Call<'_>, rest: &str) -> Result<String> {
    let (plugin, after) = word(rest);
    let plugin = need(plugin, "插件 ID")?;
    if !call.who.admin {
        return Err(unavailable());
    }
    let before: i64 = match after {
        "" => i64::MAX,
        after => after
            .parse()
            .map_err(|_| said("游标必须是数字，见上一页的 next_cursor。"))?,
    };
    let rows = sqlx::query(
        "SELECT c.id,d.state,c.attempts,c.max_attempts,c.error_category FROM notification_outbox_control c
         JOIN notification_deliveries d USING(publication,ordinal) JOIN notification_publications p ON p.id=c.publication
         WHERE p.plugin=? AND d.state IN('failed','unknown') AND c.id<? ORDER BY c.id DESC LIMIT ?",
    )
    .bind(plugin)
    .bind(before)
    .bind(PAGE + 1)
    .fetch_all(call.store.readers())
    .await?;
    let mut items = Vec::new();
    for row in rows.iter().take(PAGE as usize) {
        items.push(
            json!({"id":row.try_get::<i64,_>("id")?,"status":row.try_get::<&str,_>("state")?,
            "attempts":row.try_get::<i64,_>("attempts")?,"max_attempts":row.try_get::<i64,_>("max_attempts")?,
            "last_error_category":row.try_get::<Option<&str>,_>("error_category")?}),
        );
    }
    let next = if rows.len() > PAGE as usize {
        items.last().map_or(Value::Null, |item| item["id"].clone())
    } else {
        Value::Null
    };
    pretty(&json!({"items":items,"next_cursor":next}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_page_is_reached_from_the_directory() {
        let listed = [manual("feature").unwrap(), manual("architecture").unwrap()].concat();
        for page in PAGES.iter() {
            assert!(listed.contains(&format!("{}：{}", page.name, page.summary)));
            assert!(manual(&page.name).unwrap().ends_with(&page.body));
        }
        assert!(manual("").unwrap().contains(CLOSING));
        assert!(manual("no-such-page").is_err());
    }

    #[test]
    fn a_question_finds_its_page() {
        assert!(
            pages("怎么教你一个技能")
                .iter()
                .any(|line| line.ends_with("manual skills"))
        );
        assert!(pages("，。").is_empty());
    }
}
