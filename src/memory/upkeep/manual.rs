//! What an administrator asks of the upkeep in chat. These are the night's own runs and items: a plan is a run that
//! waits for somebody to start it, and a run asked for has that message where a night has its slot.
use super::{UNKNOWN, enabled, output, room, run_of};
use crate::{Result, host::maintenance, identity::new_id, refused, settings};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection, sqlite::SqliteRow};
use std::collections::BTreeMap;

const PAGE: i64 = 20;
/// How long a reply waits for the plugin before it says how to look again, in seconds.
const PLANNING: i64 = 90;
const PREVIEWING: i64 = 600;

/// What a command came to. `changed` when it did something that was not done before.
pub(crate) struct Done {
    pub text: String,
    pub changed: bool,
}
fn did(text: impl Into<String>) -> Result<Done> {
    Ok(Done {
        text: text.into(),
        changed: true,
    })
}
fn told(text: impl Into<String>) -> Result<Done> {
    Ok(Done {
        text: text.into(),
        changed: false,
    })
}

struct Task {
    id: String,
    kind: String,
    plugin: String,
    state: String,
    phase: String,
    asked: bool,
}
async fn task(db: &mut SqliteConnection, id: &str, kind: &str) -> Result<Task> {
    let row = sqlx::query(
        "SELECT id,kind,plugin,state,phase,event IS NOT NULL AS asked FROM memory_upkeep_runs WHERE id=? AND kind=?",
    )
    .bind(id)
    .bind(kind)
    .fetch_optional(db)
    .await?
    .ok_or_else(|| {
        refused(if kind == "dream" {
            "没有找到该 Dream 任务。"
        } else {
            "没有找到 Self Reflection 运行记录。"
        })
    })?;
    Ok(Task {
        id: row.try_get("id")?,
        kind: row.try_get("kind")?,
        plugin: row.try_get("plugin")?,
        state: row.try_get("state")?,
        phase: row.try_get("phase")?,
        asked: row.try_get("asked")?,
    })
}
/// The installation that keeps the memory, while it is connected.
async fn keeper(db: &mut SqliteConnection) -> Result<String> {
    sqlx::query_scalar(
        "SELECT plugin FROM host_installations i WHERE online AND enabled
          AND EXISTS(SELECT 1 FROM json_each(i.grants) WHERE value='maintenance.upkeep.next') ORDER BY plugin LIMIT 1",
    )
    .fetch_optional(db)
    .await?
    .ok_or_else(|| refused("记忆整理插件没有运行，没有开始。"))
}
fn on(kind: &str) -> Result<()> {
    if enabled(kind) {
        return Ok(());
    }
    Err(refused(if kind == "dream" {
        "Dream 当前未启用。"
    } else {
        "Self Reflection 当前未启用。"
    }))
}
/// Everything a run needs before it may spend anything.
async fn able(db: &mut SqliteConnection, kind: &str) -> Result<String> {
    on(kind)?;
    let other: Option<String> =
        sqlx::query_scalar("SELECT id FROM memory_upkeep_runs WHERE kind=? AND state='running'")
            .bind(kind)
            .fetch_optional(&mut *db)
            .await?;
    if let Some(other) = other {
        return Err(refused(format!(
            "任务 {other} 正在运行，等它结束或先取消它。"
        )));
    }
    let plugin = keeper(db).await?;
    if !maintenance::upkeep_ready(db, &plugin, kind).await? {
        return Err(refused("没有配置可用的模型，没有开始。"));
    }
    Ok(plugin)
}

/// Receipts belong to the installation that asked: another one would pay for the same question again.
fn own(run: &Task, plugin: &str) -> Result<()> {
    if run.plugin == plugin {
        return Ok(());
    }
    Err(refused(
        "这次任务属于另一个记忆整理插件，不能接着做。请重新开始一次。",
    ))
}

// ------------------------------------------------------------------ plan and preview

/// Whether the answer to this command is still being worked on.
pub(crate) async fn waits(
    db: &mut SqliteConnection,
    event: i64,
    name: &str,
    rest: &str,
) -> Result<bool> {
    Ok(match name {
        "dream plan" => {
            sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM memory_upkeep_runs WHERE event=? AND kind='dream' AND state='planned' AND phase='organize'
                  AND unixepoch('now')-unixepoch(started_at)<?)",
            )
            .bind(event)
            .bind(PLANNING)
            .fetch_one(db)
            .await?
        }
        "dream preview" => {
            let mut given = rest.split_whitespace();
            let (run, number) = (given.next(), given.next().and_then(|n| n.parse::<i64>().ok()));
            sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM memory_upkeep_items i JOIN memory_upkeep_runs r ON r.id=i.run WHERE i.run=? AND i.number=?
                  AND r.state='planned' AND i.state IN('queued','open') AND i.preview='asked' AND unixepoch('now')-i.asked_at<?)",
            )
            .bind(run)
            .bind(number)
            .bind(PREVIEWING)
            .fetch_one(db)
            .await?
        }
        _ => false,
    })
}

/// Group what is similar and say what asking about it may cost. Nothing is sent and no memory changes.
pub(crate) async fn plan(db: &mut SqliteConnection, event: i64) -> Result<Done> {
    let known: Option<(String, String)> =
        sqlx::query_as("SELECT id,phase FROM memory_upkeep_runs WHERE event=? AND kind='dream'")
            .bind(event)
            .fetch_optional(&mut *db)
            .await?;
    let Some((id, phase)) = known else {
        on("dream")?;
        let plugin = keeper(db).await?;
        let id = new_id(db).await?;
        sqlx::query("INSERT INTO memory_upkeep_runs(id,plugin,kind,event,zone,state,phase) VALUES(?,?,'dream',?,?,'planned','organize')")
            .bind(&id).bind(plugin).bind(event).bind(&settings::get().dream.zone).execute(db).await?;
        return did(format!(
            "Dream 计划 {id} 正在分组，还没有调用模型。用 dream status {id} 查看结果。"
        ));
    };
    if phase == "organize" {
        return told(format!(
            "Dream 计划 {id} 还在分组，还没有调用模型。用 dream status {id} 查看结果。"
        ));
    }
    told(planned(db, &id).await?)
}
/// What one question may come to, in words.
fn each(what: &str, most: i64) -> String {
    let models = most / 2;
    if models > 1 {
        format!(
            "{what}最多 {most} 次请求：首次和一次修复，各自被拒绝时依次换用备用模型，最多试 {models} 个。"
        )
    } else {
        format!("{what}最多 {most} 次请求：首次和一次修复。")
    }
}
async fn planned(db: &mut SqliteConnection, id: &str) -> Result<String> {
    // Whether a group may still be asked about: one whose preview is there is not asked again.
    let groups: Vec<(i64, i64, bool)> = sqlx::query_as(
        "SELECT number,json_array_length(subject,'$.facts'),state IN('queued','open') AND preview IS NOT 'ready' FROM memory_upkeep_items
         WHERE run=? AND kind='cluster' AND state<>'skipped' ORDER BY ordinal",
    )
    .bind(id)
    .fetch_all(&mut *db)
    .await?;
    let (plugin, sent, chosen): (String, i64, i64) =
        sqlx::query_as("SELECT plugin,calls,selections FROM memory_upkeep_runs WHERE id=?")
            .bind(id)
            .fetch_one(&mut *db)
            .await?;
    let most = maintenance::upkeep_most(db, &plugin, "dream").await?;
    let elsewhere: i64 = sqlx::query_scalar(&format!(
        "SELECT count(DISTINCT t.number) FROM memory_upkeep_sent t JOIN memory_facts f ON f.number=t.number AND f.revision=t.version
         JOIN memory_upkeep_items i ON i.id=t.item WHERE t.purpose='cluster' AND t.what='fact' AND f.status='active' AND i.run<>? AND {}",
        super::sent::HELD
    ))
    .bind(id)
    .fetch_one(&mut *db)
    .await?;
    let facts = super::facts::load(db, None).await?.len();
    let settings = settings::get();
    let count = i64::try_from(groups.len())?;
    let open = i64::try_from(groups.iter().filter(|group| group.2).count())?;
    let calls = (most * open).min((settings.dream.calls - sent).max(0));
    let mut text = format!(
        "Dream 计划 {id}：正式记忆 {facts}，候选簇 {count}，预计最多调用 {calls} 次；使用 start 启动。\n{}\n开始后还会挑选常驻记忆、经历目录和人物画像，最多再调用 {} 次。",
        each("每组", most),
        (settings.retrieval.selections - chosen).max(0)
    );
    if elsewhere > 0 {
        text += &format!(
            "\n另有 {elsewhere} 条记忆不在这个计划里：别的任务已经为它们发过请求，结果还没有写入，或者结果未知、不会重发。"
        );
    }
    if let Some((first, ..)) = groups.first() {
        let shown: Vec<String> = groups
            .iter()
            .take(30)
            .map(|(number, facts, _)| format!("{number}（{facts} 条）"))
            .collect();
        text += &format!(
            "\n组号：{}。先看一组的改写：dream preview {id} {first}（会产生费用，start 时不再付一次）。",
            shown.join("、")
        );
    }
    Ok(text)
}

/// Ask about one group of a plan and show the answer without applying it. Starting the plan uses that same answer.
pub(crate) async fn preview(
    db: &mut SqliteConnection,
    reader: &str,
    run: &str,
    group: i64,
) -> Result<Done> {
    let run = task(db, run, "dream").await?;
    let row = sqlx::query(
        "SELECT id,kind,state,preview,reason,held,aliases,execution FROM memory_upkeep_items WHERE run=? AND number=?",
    )
    .bind(&run.id)
    .bind(group)
    .fetch_optional(&mut *db)
    .await?
    .filter(|row| row.try_get::<&str, _>("kind").is_ok_and(|kind| kind == "cluster"))
    .ok_or_else(|| refused("没有找到该 Dream 候选簇。"))?;
    if run.state != "planned" {
        return Err(refused("只有还没有开始的计划可以预览。"));
    }
    let preview: Option<&str> = row.try_get("preview")?;
    match (row.try_get::<&str, _>("state")?, preview) {
        ("open", Some("ready")) => {
            let execution: &str = row.try_get("execution")?;
            if super::current(db, execution).await.is_err() {
                return Err(refused("Dream 候选簇快照已经变化，请重新 plan。"));
            }
            super::inherit(db, reader, execution).await?;
            told(shown(db, group, &row).await?)
        }
        ("queued" | "open", Some(_)) => told(format!(
            "第 {group} 组的预览还没有完成。稍后重发同一条命令读取，不会再付一次。"
        )),
        ("queued" | "open", None) => {
            on("dream")?;
            let owner = keeper(db).await?;
            if owner != run.plugin || !maintenance::upkeep_ready(db, &owner, "dream").await? {
                return Err(refused("没有配置可用的模型，没有预览。"));
            }
            let open = run_of(db, &run.plugin, &run.id).await?;
            if !room(&open, "cluster") {
                return Err(refused("这个计划的调用次数已经用完，没有预览。"));
            }
            sqlx::query("UPDATE memory_upkeep_items SET preview='asked',asked_at=unixepoch('now') WHERE run=? AND number=?")
                .bind(&run.id).bind(group).execute(db).await?;
            did(format!(
                "已开始预览第 {group} 组。稍后重发同一条命令读取，不会再付一次。"
            ))
        }
        _ => Err(refused(format!(
            "第 {group} 组没有预览：{}。",
            row.try_get::<Option<&str>, _>("reason")?
                .unwrap_or("没有结果")
        ))),
    }
}
async fn shown(db: &mut SqliteConnection, group: i64, row: &SqliteRow) -> Result<String> {
    let aliases: Value = serde_json::from_str(row.try_get("aliases")?)?;
    let reply: Value = serde_json::from_str(row.try_get("held")?)?;
    let facts: BTreeMap<String, i64> = serde_json::from_value(aliases["facts"].clone())?;
    let named = |names: &[String]| {
        let numbers: Vec<String> = names
            .iter()
            .filter_map(|name| facts.get(name).map(i64::to_string))
            .collect();
        numbers.join(",")
    };
    let numbers: Vec<i64> = facts.values().copied().collect();
    let source: usize = super::facts::load(db, Some(&numbers))
        .await?
        .values()
        .map(|fact| fact.body.chars().count())
        .sum();
    let (mut lines, mut written) = (vec![], 0);
    for (index, action) in output::actions(&reply)?.iter().enumerate() {
        lines.push(format!(
            "[{}] {} 来源 {}",
            index + 1,
            action.operation.name(),
            named(&action.source_refs)
        ));
        if let Some(content) = action.content.as_deref().filter(|text| !text.is_empty()) {
            written += content.chars().count();
            lines.push(content.to_owned());
        }
        for (index, part) in action.outputs.iter().enumerate() {
            written += part.content.chars().count();
            lines.push(format!(
                "  输出 {} 来源 {} 重要度 {}",
                index + 1,
                named(&part.source_refs),
                part.importance
            ));
            lines.push(part.content.clone());
        }
    }
    let numbers: Vec<String> = numbers.iter().map(i64::to_string).collect();
    Ok(format!(
        "Dream 只读预览，第 {group} 组，记忆 {}。\n正文 {source} → {written} 字符；尚未写入。start 时直接用这份结果，不再付一次。\n{}",
        numbers.join(","),
        lines.join("\n")
    ))
}

// ------------------------------------------------------------------ start, cancel, resume, retry

/// Which runs each of the three words takes up.
pub(crate) const START: &[&str] = &["planned", "cancelled", "partial_failed"];
pub(crate) const RESUME: &[&str] = &["cancelled"];
pub(crate) const RETRY: &[&str] = &["partial_failed", "failed"];

/// Start a plan, or go on with a run that was cancelled or left something undone. What is known to have failed is asked
/// again under a new key; what may have been answered without our knowing is not.
pub(crate) async fn start(db: &mut SqliteConnection, id: &str, from: &[&str]) -> Result<Done> {
    let run = task(db, id, "dream").await?;
    if !from.contains(&run.state.as_str()) {
        return Err(refused(format!(
            "Dream 任务 {id} 当前是 {}，不能这样做。",
            run.state
        )));
    }
    if run.asked && run.phase == "organize" {
        return Err(refused(if run.state == "planned" {
            "这个计划还在分组，稍后再开始。"
        } else {
            "这个计划在分组完成前就取消了，请重新 plan。"
        }));
    }
    let plugin = able(db, "dream").await?;
    own(&run, &plugin)?;
    let again = if run.state == "planned" {
        0
    } else {
        requeue(db, id, None).await?
    };
    let unknown: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM memory_upkeep_items WHERE run=? AND state='failed' AND reason=?",
    )
    .bind(id)
    .bind(UNKNOWN)
    .fetch_one(&mut *db)
    .await?;
    let lost = if unknown > 0 {
        format!("另有 {unknown} 组发出后结果未知，没有重发。")
    } else {
        String::new()
    };
    let failed = matches!(run.state.as_str(), "partial_failed" | "failed");
    if failed && again == 0 {
        return Err(refused(format!("没有可以重试的组。{lost}")));
    }
    let phase = if run.state == "cancelled" {
        run.phase.as_str()
    } else {
        "clusters"
    };
    go(db, id, &plugin, phase).await?;
    let open = run_of(db, &plugin, id).await?;
    if failed && !room(&open, "cluster") && !room(&open, "profile") {
        return Err(refused(
            "这次任务的调用次数已经用完，没有重试。请重新 plan。",
        ));
    }
    did(format!("Dream 任务 {id} 已进入 running。{lost}"))
}
async fn go(db: &mut SqliteConnection, id: &str, plugin: &str, phase: &str) -> Result<()> {
    sqlx::query("UPDATE memory_upkeep_runs SET state='running',phase=?,plugin=?,completed_at=NULL,started_at=CURRENT_TIMESTAMP WHERE id=?")
        .bind(phase).bind(plugin).bind(id).execute(&mut *db).await?;
    sqlx::query("UPDATE memory_upkeep_items SET preview=NULL WHERE run=? AND preview='asked'")
        .bind(id)
        .execute(db)
        .await?;
    Ok(())
}
/// Queue again what a run is known not to have done, all of it or one item.
pub(super) async fn requeue(
    db: &mut SqliteConnection,
    run: &str,
    item: Option<i64>,
) -> Result<u64> {
    Ok(sqlx::query(
        "UPDATE memory_upkeep_items SET state='queued',reason=NULL,attempt=1,round=round+1,sent=0,fingerprint='',held=NULL
         WHERE run=?1 AND (?2 IS NULL OR number=?2) AND NOT EXISTS(SELECT 1 FROM memory_upkeep_sent t WHERE t.item=memory_upkeep_items.id AND t.state='out')
          AND ((state='failed' AND reason NOT IN('reply_unknown','source_erased'))
          OR (state='skipped' AND reason IN('budget','run_closed')))",
    )
    .bind(run)
    .bind(item)
    .execute(db)
    .await?
    .rows_affected())
}
/// Stop before the next request. One that is already out is read if the run goes on, and never sent again.
pub(crate) async fn cancel(db: &mut SqliteConnection, id: &str) -> Result<Done> {
    let done = sqlx::query("UPDATE memory_upkeep_runs SET state='cancelled',completed_at=CURRENT_TIMESTAMP WHERE id=? AND kind='dream' AND state IN('planned','running')")
        .bind(id).execute(&mut *db).await?;
    if done.rows_affected() == 0 {
        return Err(refused("Dream 任务不存在或当前不能取消。"));
    }
    let out: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM memory_upkeep_items WHERE run=? AND state='open' AND sent>0",
    )
    .bind(id)
    .fetch_one(db)
    .await?;
    did(if out > 0 {
        "Dream 任务已取消。已经发出的一次请求不会重发，它的结果会照常结算，resume 时才写入。"
    } else {
        "Dream 任务已取消。"
    })
}

// ------------------------------------------------------------------ reflection

/// Read what was said in every conversation since the last time, however little it is.
pub(crate) async fn reflect(db: &mut SqliteConnection, event: i64) -> Result<Done> {
    let known: Option<String> =
        sqlx::query_scalar("SELECT id FROM memory_upkeep_runs WHERE event=? AND kind='reflection'")
            .bind(event)
            .fetch_optional(&mut *db)
            .await?;
    if let Some(id) = known {
        return told(reflection(db, &id, 1).await?);
    }
    let plugin = able(db, "reflection").await?;
    let id = new_id(db).await?;
    let settings = &settings::get().reflection;
    let most = maintenance::upkeep_most(db, &plugin, "reflection").await?;
    sqlx::query("INSERT INTO memory_upkeep_runs(id,plugin,kind,event,zone,state,phase) VALUES(?,?,'reflection',?,?,'running','batches')")
        .bind(&id).bind(plugin).bind(event).bind(settings.zone()).execute(db).await?;
    did(format!(
        "Self Reflection {id} 已开始，最多 {} 批，并受每日上限约束。{}用 self-reflection status {id} 查看结果。",
        settings.batches,
        each("每批", most)
    ))
}
pub(crate) async fn reflect_again(db: &mut SqliteConnection, batch: i64) -> Result<Done> {
    let row: Option<(String, bool)> = sqlx::query_as(
        "SELECT i.run,EXISTS(SELECT 1 FROM memory_upkeep_cursors c WHERE c.entry=json_extract(i.subject,'$.entry')
           AND c.through>json_extract(i.subject,'$.after')) AS read FROM memory_upkeep_items i JOIN memory_upkeep_runs r ON r.id=i.run WHERE i.number=? AND i.kind='reflect' AND r.state<>'running'",
    )
    .bind(batch)
    .fetch_optional(&mut *db)
    .await?;
    let Some((run, read)) = row else {
        return Err(refused("没有可重试的失败批次。"));
    };
    let plugin = able(db, "reflection").await?;
    own(&task(db, &run, "reflection").await?, &plugin)?;
    if requeue(db, &run, Some(batch)).await? == 0 {
        return Err(refused(
            "没有可重试的失败批次。发出后结果未知的批次不会重发。",
        ));
    }
    if read {
        return Err(refused("这批消息后来已经读过，没有再读。"));
    }
    go(db, &run, &plugin, "finish").await?;
    did("已登记原批次重试，保留预算和回执。")
}
/// Counts and batch numbers of a run, a page of failures at a time. Nothing that was said.
pub(crate) async fn reflection(db: &mut SqliteConnection, id: &str, page: i64) -> Result<String> {
    let run = task(db, id, "reflection").await?;
    status(db, &run, page).await
}

// ------------------------------------------------------------------ what a run did

/// Every run of a kind, the newest first.
pub(crate) async fn list(db: &mut SqliteConnection, kind: &str) -> Result<Value> {
    let rows = sqlx::query(
        "SELECT r.*,(SELECT count(*) FROM memory_upkeep_items i WHERE i.run=r.id AND i.kind='cluster') AS clusters
         FROM memory_upkeep_runs r WHERE r.kind=? ORDER BY r.number DESC LIMIT ?",
    )
    .bind(kind)
    .bind(PAGE)
    .fetch_all(db)
    .await?;
    rows.iter()
        .map(|row| {
            Ok(json!({"id":row.try_get::<&str,_>("id")?,"state":row.try_get::<&str,_>("state")?,
                "slot":row.try_get::<Option<&str>,_>("slot")?,"asked_for":row.try_get::<Option<i64>,_>("event")?.is_some(),
                "clusters":row.try_get::<i64,_>("clusters")?,"calls":row.try_get::<i64,_>("calls")?+row.try_get::<i64,_>("selections")?,
                "started_at":row.try_get::<&str,_>("started_at")?}))
        })
        .collect::<Result<Vec<_>>>()
        .map(Value::Array)
}
pub(crate) async fn dream(db: &mut SqliteConnection, id: &str) -> Result<String> {
    let run = task(db, id, "dream").await?;
    if run.state == "planned" {
        return plan_text(db, &run).await;
    }
    status(db, &run, 1).await
}
async fn plan_text(db: &mut SqliteConnection, run: &Task) -> Result<String> {
    if run.phase == "organize" {
        return Ok(format!("Dream 计划 {} 还在分组，还没有调用模型。", run.id));
    }
    planned(db, &run.id).await
}
async fn status(db: &mut SqliteConnection, run: &Task, page: i64) -> Result<String> {
    let row = sqlx::query("SELECT * FROM memory_upkeep_runs WHERE id=?")
        .bind(&run.id)
        .fetch_one(&mut *db)
        .await?;
    let counts: Vec<(String, i64)> = sqlx::query_as(
        "SELECT CASE WHEN reason='reply_unknown' THEN 'unknown' ELSE state END AS what,count(*) FROM memory_upkeep_items WHERE run=? GROUP BY 1 ORDER BY 1",
    )
    .bind(&run.id)
    .fetch_all(&mut *db)
    .await?;
    let counted = |what: &str| counts.iter().find(|c| c.0 == what).map_or(0, |c| c.1);
    let failures: Vec<(i64, String, String)> = sqlx::query_as(
        "SELECT number,kind,coalesce(reason,'') FROM memory_upkeep_items WHERE run=? AND state='failed' ORDER BY ordinal LIMIT 10 OFFSET ?",
    )
    .bind(&run.id)
    .bind((page - 1) * 10)
    .fetch_all(&mut *db)
    .await?;
    let undone: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM memory_upkeep_operations o JOIN memory_upkeep_items i ON i.id=o.item WHERE i.run=? AND o.rolled_back_at IS NOT NULL",
    )
    .bind(&run.id)
    .fetch_one(db)
    .await?;
    let name = if run.kind == "dream" {
        "Dream 任务"
    } else {
        "Self Reflection"
    };
    let origin = match row.try_get::<Option<&str>, _>("slot")? {
        Some(slot) => format!("定时 {slot}"),
        None => "手动".into(),
    };
    let mut lines = vec![
        format!("{name} {} [{}]（{origin}）", run.id, run.state),
        format!(
            "开始 {}；结束 {}（UTC）；步骤 {}",
            row.try_get::<&str, _>("started_at")?,
            row.try_get::<Option<&str>, _>("completed_at")?
                .unwrap_or("尚未结束"),
            run.phase
        ),
        format!(
            "完成 {}，跳过 {}，失败 {}，结果未知 {}，等待 {}；已发出请求 {} 次，修复和备用模型也算。",
            counted("applied"),
            counted("skipped"),
            counted("failed"),
            counted("unknown"),
            counted("queued") + counted("open"),
            row.try_get::<i64, _>("calls")? + row.try_get::<i64, _>("selections")?
        ),
    ];
    if undone > 0 {
        lines.push(format!("已回滚 {undone} 步。"));
    }
    for (number, kind, reason) in failures {
        lines.push(if reason == UNKNOWN {
            format!("批次 {number} [{kind}]：发出后结果未知，不会重发。")
        } else {
            format!("批次 {number} [{kind}]：{reason}。")
        });
    }
    Ok(lines.join("\n"))
}
/// The groups and the operations of a run, by number. Their text is read with `memory show`.
pub(crate) async fn show(db: &mut SqliteConnection, id: &str, page: i64) -> Result<String> {
    let run = task(db, id, "dream").await?;
    let skip = (page - 1) * PAGE;
    let groups = sqlx::query(
        "SELECT number,kind,state,reason,sent,CASE kind WHEN 'cluster' THEN (SELECT group_concat(value) FROM json_each(subject,'$.facts')) END AS facts
         FROM memory_upkeep_items WHERE run=? ORDER BY ordinal LIMIT ? OFFSET ?",
    )
    .bind(&run.id).bind(PAGE).bind(skip).fetch_all(&mut *db).await?;
    let mut lines = vec![];
    for row in groups {
        lines.push(format!(
            "组 {} [{}] {} 记忆={} 请求={} 原因={}",
            row.try_get::<i64, _>("number")?,
            row.try_get::<&str, _>("state")?,
            row.try_get::<&str, _>("kind")?,
            row.try_get::<Option<&str>, _>("facts")?.unwrap_or("-"),
            row.try_get::<i64, _>("sent")?,
            row.try_get::<Option<&str>, _>("reason")?.unwrap_or("-")
        ));
    }
    let operations = sqlx::query(
        "SELECT o.id,o.kind,o.rolled_back_at,i.number,(SELECT group_concat(json_extract(value,'$.fact')) FROM json_each(o.before)) AS sources,
          (SELECT group_concat(json_extract(value,'$.fact')) FROM json_each(o.after)) AS touched
         FROM memory_upkeep_operations o JOIN memory_upkeep_items i ON i.id=o.item WHERE i.run=? ORDER BY o.id LIMIT ? OFFSET ?",
    )
    .bind(&run.id).bind(PAGE).bind(skip).fetch_all(db).await?;
    for row in operations {
        lines.push(format!(
            "operation {} [{}/{}] 组={} 来源={} 涉及={}",
            row.try_get::<i64, _>("id")?,
            row.try_get::<&str, _>("kind")?,
            if row.try_get::<Option<&str>, _>("rolled_back_at")?.is_some() {
                "rolled_back"
            } else {
                "applied"
            },
            row.try_get::<i64, _>("number")?,
            row.try_get::<Option<&str>, _>("sources")?.unwrap_or("-"),
            row.try_get::<Option<&str>, _>("touched")?.unwrap_or("-")
        ));
    }
    Ok(if lines.is_empty() {
        "该页没有 Dream 簇。".into()
    } else {
        lines.join("\n")
    })
}

/// Take back one operation, or a whole run from its newest. It says where it stopped and why.
pub(crate) async fn back(db: &mut SqliteConnection, what: &str, id: &str) -> Result<Done> {
    if what == "operation" {
        let number = id
            .parse::<i64>()
            .map_err(|_| refused("operation 编号必须是数字，见 dream show。"))?;
        let kind: Option<String> = sqlx::query_scalar(
            "SELECT r.kind FROM memory_upkeep_operations o JOIN memory_upkeep_items i ON i.id=o.item JOIN memory_upkeep_runs r ON r.id=i.run WHERE o.id=?",
        )
        .bind(number)
        .fetch_optional(&mut *db)
        .await?;
        if kind.is_some_and(|kind| kind != "dream") {
            return Err(refused(
                "这个 operation 属于 Self Reflection，不是 Dream，没有回滚。",
            ));
        }
        let result = super::rollback(db, None, None, Some(number))
            .await
            .map_err(|error| match crate::said(&*error).as_str() {
                "no_such_operation" => refused("没有可回滚的 operation。"),
                "run_in_progress" => refused("任务还没有结束，先取消再回滚。"),
                _ => error,
            })?;
        let result = &result["operations"][0];
        if result["rolled_back"] == true {
            return did("Dream operation 已回滚。");
        }
        return Err(refused(match result["reason"].as_str() {
            Some("already_rolled_back") => "没有可回滚的 operation：它已经回滚过。",
            Some("changed_since") => "没有回滚：它改过的记忆后来又变了。先处理后来的改动。",
            Some("no_place") => {
                "没有回滚：常驻记忆或经历目录已经满了，放不回原来的条目。先取下几条再回滚。"
            }
            _ => "没有回滚：原来的文字已经不在。",
        }));
    }
    if what != "run" {
        return Err(refused("要写明 run 或 operation。"));
    }
    let run = task(db, id, "dream").await?;
    if matches!(run.state.as_str(), "planned" | "running") {
        return Err(refused("任务还没有结束，先取消再回滚。"));
    }
    let result = super::rollback(db, None, Some(id), None).await?;
    let steps = result["operations"].as_array().cloned().unwrap_or_default();
    let done = steps.iter().filter(|s| s["rolled_back"] == true).count();
    let stopped = steps.iter().find(|s| s["rolled_back"] != true);
    if done > 0 {
        let state = if stopped.is_some() {
            "rolling_back"
        } else {
            "rolled_back"
        };
        sqlx::query("UPDATE memory_upkeep_runs SET state=? WHERE id=?")
            .bind(state)
            .bind(id)
            .execute(&mut *db)
            .await?;
        // It cannot go on any more: what it had left to do frees its material.
        super::shut(db, id).await?;
    }
    let mut text = format!("Dream run 已回滚 {done} 个 operation。");
    if let Some(step) = stopped {
        text += &format!(
            "停在 operation {}：{}，更早的也没有动。",
            step["operation"],
            match step["reason"].as_str() {
                Some("changed_since") => "它改过的记忆后来又变了",
                Some("no_place") => "常驻记忆或经历目录已经满了，放不回原来的条目",
                _ => "原来的文字已经不在",
            }
        );
    }
    // As upstream: an undo restores memories, not what a run chose from them.
    text += "\n只恢复记忆和它们原来的位置。这次另外挑选的常驻记忆、经历目录和人物画像不还原，下一次 Dream 会重新挑选。";
    Ok(Done {
        text,
        changed: done > 0,
    })
}
