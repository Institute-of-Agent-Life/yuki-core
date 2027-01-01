//! A command that names its person's saved credentials. The Host decides who is asking, takes the values from
//! their file and gives them to the Manager's private method itself: no plugin process, argument, call record,
//! log or result carries one, only their names. The Manager masks the values in the command's output.
use super::{
    Change, calls,
    personal::{
        device_link::{self, Outcome, refused},
        devices_api::{self, Submitted},
    },
    write,
};
use crate::{
    Result,
    ingress::admit::{Frame, Kind, Segment},
    privacy::secrets,
    store::Store,
    tools::contract::Refusal,
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::BTreeSet;

/// Bookkeeping of the Manager that says nothing to the model.
const INTERNAL: [&str; 5] = ["retryable", "uncertain", "error", "completion", "manager"];

pub(super) fn named(request: &calls::Request) -> bool {
    request.method == "tool.call"
        && request.name == "terminal_exec"
        && request.args.get("secrets").is_some()
}

pub(super) async fn run(
    store: &Store,
    request: &calls::Request,
    generation: &str,
    handle: &str,
) -> Result<Value> {
    let perform = perform(store, request, handle);
    device_link::carry(store, request, generation, handle, perform).await
}

async fn perform(store: &Store, request: &calls::Request, handle: &str) -> Result<Outcome> {
    let names: Option<BTreeSet<String>> = request.args["secrets"].as_array().and_then(|names| {
        names
            .iter()
            .map(|name| name.as_str().map(str::to_owned))
            .collect()
    });
    let Some(names) = names.filter(|names| !names.is_empty()) else {
        return Ok(refused(
            "secrets_unavailable",
            "密钥名称无效，命令没有执行。",
        ));
    };
    let owners = {
        let mut db = store.readers().begin().await?;
        match owners(&mut db, &request.execution).await? {
            Ok(owners) => owners,
            Err(refusal) => return Ok(Outcome::Refused(refusal.error, refusal.message)),
        }
    };
    let Some(path) = store.command_secrets.clone() else {
        return Ok(refused("secret_unavailable", "无法访问私有密钥文件。"));
    };
    let now = chrono::DateTime::<chrono::Utc>::from(std::time::SystemTime::now())
        .to_rfc3339_opts(chrono::SecondsFormat::Secs, false);
    let wanted: Vec<String> = names.into_iter().collect();
    let removed = secrets::removed(store).await?;
    let values = tokio::task::spawn_blocking(move || {
        secrets::resolve(&path, &owners, &wanted, &now, &removed)
    })
    .await?;
    let values = match values {
        Ok(values) => Value::Object(values),
        Err(refusal) => return Ok(Outcome::Refused(refusal.error, refusal.message)),
    };
    let mut args = request.args.clone();
    if let Some(map) = args.as_object_mut() {
        map.remove("on_finish");
    }
    let work: Option<String> =
        sqlx::query_scalar("SELECT work FROM terminal_work_calls WHERE handle=?")
            .bind(handle)
            .fetch_one(store.readers())
            .await?;
    if let Some(work) = work {
        args["env"] = json!({"YUKI_WORK_ID":work});
    }
    let manager = devices_api::manager().await;
    if let Some(manager) = manager.clone() {
        let handle = handle.to_owned();
        let towards = super::terminal_work::Found::Towards { handle, manager };
        write(store, Change::CommandFound(towards)).await?;
    }
    let mut lost = false;
    let mut answer =
        match devices_api::submit_private(&args, &values, handle, manager.as_deref()).await {
            Submitted::Answer(answer) => answer,
            Submitted::Unsent => {
                return Ok(refused(
                    "sandbox_unavailable",
                    "Yuki 的环境暂时连不上，本次没有执行",
                ));
            }
            // Looked up under its original request, never sent again.
            Submitted::Lost => {
                lost = true;
                devices_api::rpc(
                    "get_code_run_by_request",
                    json!({"request_id":handle}),
                    handle,
                )
                .await?
            }
        };
    let run = answer["run_id"].as_str().map(str::to_owned);
    if let Some(run) = &run {
        // The Host handed it over itself, so its record does not depend on the plugin that names it.
        let (handle, run) = (handle.to_owned(), run.clone());
        let manager = answer["manager"].as_str().map(str::to_owned);
        let runs = super::terminal_work::Found::Runs {
            handle,
            run,
            manager,
        };
        write(store, Change::CommandFound(runs)).await?;
    }
    let error = answer["error"]
        .as_str()
        .filter(|error| !error.is_empty())
        .map(str::to_owned);
    if answer["uncertain"] == true
        || error.is_some() && answer["status"] == "unknown"
        || run.is_none() && (lost || answer["admitted"] != false)
    {
        return Ok(Outcome::Unknown);
    }
    if let Some(error) = &error
        && run.is_none()
    {
        if error == "environment_replaced" {
            devices_api::forget_manager();
        }
        let message = answer["message"]
            .as_str()
            .unwrap_or(match error.as_str() {
                "environment_unavailable" => "Yuki 的环境没有就绪，本次没有执行",
                "environment_replaced" => "Yuki 的环境刚换过，本次没有执行；可以重新执行",
                _ => "命令没有执行",
            })
            .to_owned();
        return Ok(Outcome::Refused(error.clone(), message));
    }
    if let Some(map) = answer.as_object_mut() {
        map.retain(|key, value| !value.is_null() && !INTERNAL.contains(&key.as_str()));
    }
    Ok(match error {
        // It ran: the answer keeps its run and its exit.
        Some(error) => Outcome::Failed(error, answer),
        None => Outcome::Done(answer),
    })
}

/// The person who may use their credentials here and the people merged into them: only the author of the
/// message, in their own words, or of the schedule that `exec` or its Work came from (upstream for_command).
async fn owners(
    db: &mut SqliteConnection,
    exec: &str,
) -> Result<std::result::Result<Vec<String>, Refusal>> {
    let refuse = |message: &str| Ok(Err(Refusal::new("secret_owner_required", message)));
    let work: Option<(String, bool)> = sqlx::query_as(
        "SELECT w.owner_execution,w.parent IS NOT NULL OR EXISTS(SELECT 1 FROM work_delegations WHERE work=w.id)
          OR EXISTS(SELECT 1 FROM work_mail WHERE work=w.id AND kind='observation')
         FROM work_runs r JOIN work_nodes w ON w.id=r.work WHERE r.execution=?",
    )
    .bind(exec)
    .fetch_optional(&mut *db)
    .await?;
    let origin = match work {
        Some((_, true)) => return refuse("只有本人发起的任务可以使用密钥。"),
        Some((origin, false)) => origin,
        None => exec.to_owned(),
    };
    let row = sqlx::query(
        "SELECT x.origin,x.original_actor,x.source,o.kind,s.owner,e.envelope,e.raw_actor FROM executions x
         LEFT JOIN main_origins o ON o.ref=x.origin LEFT JOIN events e ON e.id=x.source
         LEFT JOIN schedule_occurrences t ON t.id=x.source_occurrence LEFT JOIN schedules s ON s.id=t.schedule
         WHERE x.id=?",
    )
    .bind(&origin)
    .fetch_one(&mut *db)
    .await?;
    let person = if row.get::<Option<&str>, _>("origin").is_none() {
        let author: Option<String> = row.get("raw_actor");
        let own = match (
            row.get::<Option<i64>, _>("source"),
            row.get::<Option<&str>, _>("envelope"),
        ) {
            (Some(event), Some(envelope))
                if author == row.get::<Option<String>, _>("original_actor") =>
            {
                spoken(db, event, envelope).await?
            }
            _ => false,
        };
        author.filter(|_| own)
    } else if row.get::<Option<&str>, _>("kind") == Some("schedule") {
        // A schedule of Yuki's own is owned by no person, and finds none below.
        row.get("owner")
    } else {
        return refuse("只有本人发起的任务可以使用密钥。");
    };
    let Some(person) = person else {
        return refuse("需要本人消息或本人创建的定时安排。");
    };
    let root: Option<String> = sqlx::query_scalar(
        "SELECT root.id FROM persons p JOIN persons root ON root.id=coalesce(p.current_root,p.id)
         WHERE p.id=? AND p.enabled AND root.enabled",
    )
    .bind(person)
    .fetch_optional(&mut *db)
    .await?;
    let Some(root) = root else {
        return refuse("需要当前可用的本人身份。");
    };
    let merged: Vec<String> =
        sqlx::query_scalar("SELECT id FROM persons WHERE current_root=? ORDER BY id")
            .bind(&root)
            .fetch_all(db)
            .await?;
    Ok(Ok(std::iter::once(root).chain(merged).collect()))
}

/// Whether the message holds words its author typed or said. Quotes, mentions and files are not theirs.
pub(crate) async fn spoken(db: &mut SqliteConnection, event: i64, envelope: &str) -> Result<bool> {
    let frame: Frame = serde_json::from_str(envelope)?;
    if !matches!(frame.kind, Kind::Message) {
        return Ok(false);
    }
    let mut words: String = frame
        .segments
        .iter()
        .filter_map(|segment| match segment {
            Segment::Text { text } => Some(text.as_str()),
            _ => None,
        })
        .collect();
    if words.is_empty() {
        words = sqlx::query_scalar::<_, String>(
            "SELECT text FROM history_transcripts WHERE source=? ORDER BY segment",
        )
        .bind(event)
        .fetch_all(db)
        .await?
        .concat();
    }
    if words.is_empty() && frame.segments.is_empty() {
        words = frame.text.unwrap_or_default();
    }
    Ok(!words.trim().is_empty())
}
