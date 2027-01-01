//! Steering what the memory does by itself, from chat: Dream, self-reflection, joining memories and the upkeep of the
//! index. The work is `memory::upkeep`'s; here are the words, who asked and the record of the change.
use super::{Caller, Found, changes, said};
use crate::{
    Result,
    memory::upkeep::{join, manual},
};
use serde_json::{Value, json};
use sqlx::SqliteConnection;

const HELD: [&str; 15] = [
    "merge",
    "resolve",
    "index rebuild",
    "maintenance run",
    "self-reflection run",
    "self-reflection retry",
    "dream status",
    "dream show",
    "dream plan",
    "dream preview",
    "dream start",
    "dream cancel",
    "dream resume",
    "dream retry",
    "dream rollback",
];

pub(super) fn holds(found: &Found) -> bool {
    let name = found.command.name.as_str();
    found.family.name == "memory"
        && (HELD.contains(&name) || (name == "self-reflection status" && !found.rest.is_empty()))
}

/// Whether the answer to a message is still being worked on. A tool call does not wait: it is told how to look again.
pub(super) async fn waits(
    conn: &mut SqliteConnection,
    who: &Caller,
    found: &Found,
) -> Result<bool> {
    if who.call.is_some() || !holds(found) {
        return Ok(false);
    }
    manual::waits(conn, who.event, &found.command.name, &found.rest).await
}

fn number(text: &str) -> Option<i64> {
    text.trim_start_matches('#')
        .parse()
        .ok()
        .filter(|n| (1..=1_000_000_000_000).contains(n))
}
/// The page a listing asked for, from 1.
fn page(text: Option<&&str>) -> Option<i64> {
    match text {
        None => Some(1),
        Some(text) => number(text).filter(|n| *n <= 1_000_000),
    }
}

pub(super) async fn apply(
    conn: &mut SqliteConnection,
    who: &Caller,
    found: &Found,
    prefix: &str,
) -> Result<String> {
    let done = perform(conn, who, found, prefix).await.map_err(|error| {
        // These reasons are written for the person who asked.
        match error.downcast_ref::<crate::Refused>() {
            Some(_) => said(crate::said(&*error)),
            None => error,
        }
    })?;
    if found.command.changes && done.changed {
        let target = found.rest.split_whitespace().next().unwrap_or("memory");
        let title = found.title();
        let made = changes::Record {
            command: &title,
            target,
            before: Value::Null,
            after: json!("已执行"),
            detail: json!({}),
        };
        changes::record(conn, who, &made).await?;
    }
    Ok(done.text)
}

async fn perform(
    conn: &mut SqliteConnection,
    who: &Caller,
    found: &Found,
    prefix: &str,
) -> Result<manual::Done> {
    let name = found.command.name.as_str();
    let given: Vec<&str> = found.rest.split_whitespace().collect();
    let usage = || {
        said(format!(
            "用法：{prefix}memory {name} {}",
            found.command.arguments
        ))
    };
    let changed = |text: String| manual::Done {
        text,
        changed: true,
    };
    let read = |text: String| manual::Done {
        text,
        changed: false,
    };
    match (name, given.as_slice()) {
        ("merge", [source, target]) => {
            let (Some(source), Some(target)) = (number(source), number(target)) else {
                return Err(usage());
            };
            Ok(changed(
                join::merge(conn, &who.execution, source, target).await?,
            ))
        }
        ("resolve", [kept, others @ ..]) if !others.is_empty() => {
            let others: Option<Vec<i64>> = others.iter().map(|n| number(n)).collect();
            let (Some(kept), Some(others)) = (number(kept), others) else {
                return Err(usage());
            };
            Ok(changed(
                join::resolve(conn, &who.execution, prefix, kept, &others).await?,
            ))
        }
        ("index rebuild", []) => Ok(changed(join::reindex(conn).await?)),
        ("maintenance run", []) => Ok(changed(join::expire(conn, &who.execution).await?)),
        ("self-reflection run", []) => manual::reflect(conn, who.event).await,
        ("self-reflection retry", [batch]) => {
            manual::reflect_again(conn, number(batch).ok_or_else(usage)?).await
        }
        ("self-reflection status", [run, rest @ ..]) if rest.len() < 2 => {
            let page = page(rest.first()).ok_or_else(usage)?;
            Ok(read(manual::reflection(conn, run, page).await?))
        }
        ("dream plan", []) => manual::plan(conn, who.event).await,
        ("dream preview", [run, group]) => {
            let group = number(group).ok_or_else(usage)?;
            manual::preview(conn, &who.execution, run, group).await
        }
        ("dream start", [run]) => manual::start(conn, run, manual::START).await,
        ("dream resume", [run]) => manual::start(conn, run, manual::RESUME).await,
        ("dream retry", [run]) => manual::start(conn, run, manual::RETRY).await,
        ("dream cancel", [run]) => manual::cancel(conn, run).await,
        ("dream status", [run]) => Ok(read(manual::dream(conn, run).await?)),
        ("dream show", [run, rest @ ..]) if rest.len() < 2 => {
            let page = page(rest.first()).ok_or_else(usage)?;
            Ok(read(manual::show(conn, run, page).await?))
        }
        ("dream rollback", [what @ ("run" | "operation"), id]) => {
            manual::back(conn, what, id).await
        }
        _ => Err(usage()),
    }
}
