//! What the Manager keeps for the Host: the exits of commands it was given, each acknowledged only after the
//! Host stored it, and the commands that stop with their Work. Both are read from what is stored, so a
//! restart goes on where the last pass ended.
use super::{Change, personal::devices_api, terminal_work::Exit, write};
use crate::{Result, store::Store};
use serde_json::{Value, json};
use std::time::Duration;

const POLL: Duration = Duration::from_secs(2);
const SLOWEST: Duration = Duration::from_secs(30);

pub(crate) fn start(store: Store) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        let (mut delay, mut after, mut reported) = (POLL, 0, false);
        loop {
            tokio::time::sleep(delay).await;
            let failed = pass(&store, &mut after).await.is_err();
            if failed && !reported {
                eprintln!("command exits could not be read from the Manager; retrying");
            }
            delay = if failed {
                (delay * 2).min(SLOWEST)
            } else {
                POLL
            };
            reported = failed;
        }
    })
}

async fn pass(store: &Store, after: &mut i64) -> Result<()> {
    if !devices_api::managed() {
        return Ok(());
    }
    let open: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM terminal_work_calls t JOIN host_calls c USING(handle) WHERE t.tool='terminal_exec' AND t.ended IS NULL AND c.state IN('dispatched','confirmed','unknown'))")
        .fetch_one(store.readers())
        .await?;
    if !open {
        return Ok(());
    }
    let stopped = stop(store).await;
    drain(store, after).await?;
    stopped
}

/// One page of the Manager's outbox. A record that is not this Host's stays there, and the next pass goes on
/// behind it, back to the start after the last page.
async fn drain(store: &Store, after: &mut i64) -> Result<()> {
    let page = devices_api::rpc(
        "list_code_completions",
        json!({"after":*after}),
        "completion-read",
    )
    .await?;
    let events = page["events"].as_array().ok_or("invalid completion page")?;
    let next = page["next_cursor"].as_i64().unwrap_or(0);
    let more = page["has_more"] == true;
    if more && next <= *after {
        return Err("invalid completion cursor".into());
    }
    let mut failure = None;
    for event in events {
        if let Err(error) = receive(store, event).await {
            failure = Some(error);
        }
    }
    *after = if more { next } else { 0 };
    failure.map_or(Ok(()), Err)
}

async fn receive(store: &Store, event: &Value) -> Result<()> {
    let request = event["request_id"].as_str().ok_or("invalid completion")?;
    let Some(exit) = Exit::of(request, &event["result"]) else {
        return Ok(());
    };
    let run = exit.run.clone();
    if event["run_id"] != run.as_str() {
        return Err("completion of another run".into());
    }
    if write(store, Change::CommandEnded(exit)).await? != true {
        return Ok(());
    }
    let acknowledged = devices_api::rpc(
        "ack_code_completion",
        json!({"run_id":run}),
        "completion-ack",
    )
    .await?;
    if acknowledged["acknowledged"] != true {
        return Err("completion was not acknowledged".into());
    }
    Ok(())
}

/// Stop what a Work that failed or was cancelled left running, and what a finished one asked to close. A
/// command without a Work is nobody's to stop; one whose sources were forgotten is not known any more.
async fn stop(store: &Store) -> Result<()> {
    let commands: Vec<(String, Option<String>, String)> = sqlx::query_as(
        "SELECT t.handle,t.run,w.status FROM terminal_work_calls t JOIN host_calls c USING(handle)
         JOIN executions x ON x.id=c.execution JOIN work_nodes w ON w.id=t.work
         WHERE t.tool='terminal_exec' AND t.ended IS NULL
           AND (w.status IN('failed','cancelled') OR (w.status='completed' AND t.finish='close'))
           AND (t.run IS NOT NULL OR (t.finish='close' AND c.state='unknown'))
           AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source
             OR i.source IN(SELECT event FROM main_dependencies WHERE execution=x.id)
             OR i.source IN(SELECT event FROM work_sources WHERE work=w.id))",
    )
    .fetch_all(store.readers())
    .await?;
    let mut failure = None;
    for (handle, run, status) in commands {
        // One refusal starves no other command.
        if let Err(error) = control(store, &handle, run, &status).await {
            failure = Some(error);
        }
    }
    failure.map_or(Ok(()), Err)
}

async fn control(store: &Store, handle: &str, run: Option<String>, status: &str) -> Result<()> {
    let run = match run {
        Some(run) => run,
        None => {
            // Its start was never confirmed: the original request says whether anything runs.
            let args = json!({"request_id":handle});
            let found = devices_api::rpc("get_code_run_by_request", args, handle).await?;
            if let Some(exit) = Exit::of(handle, &found) {
                write(store, Change::CommandEnded(exit)).await?;
            }
            match found["run_id"].as_str() {
                Some(run) if found["pending"] == true => run.to_owned(),
                _ => return Ok(()),
            }
        }
    };
    let action = if status == "completed" {
        "close"
    } else {
        "cancel"
    };
    let answer = devices_api::rpc(
        "terminal_control",
        json!({"run_id":run,"action":action}),
        &format!("worker-{action}:{run}"),
    )
    .await?;
    if let Some(exit) = Exit::of(handle, &answer) {
        write(store, Change::CommandEnded(exit)).await?;
    } else if answer["error"].is_string() {
        return Err("the Manager refused to stop a command".into());
    }
    Ok(())
}
