//! The merged forwards of the one message read_chat was asked about (upstream `social/history.py`, `read_forwards`):
//! their first layer, through the account that received the message. A neighbour's are never opened. What they say is
//! kept with that message's row, so that it goes when the message goes.
use super::reach;
use crate::{
    Result,
    gateway::qq::{Hub, Node},
    history::Change,
    media::forwards::{Observed, observe},
    store::{Mutation, Store},
    tools::contract::Refusal,
};
use futures_util::future::join_all;
use serde_json::{Map, Value, json};
use sqlx::SqliteConnection;
use std::collections::BTreeMap;

/// How many forwards of one message are opened. QQ sends one to a message.
const MOST: usize = 16;

pub(super) struct Asked {
    event: i64,
    stage: String,
    /// Each forward: where it stands in the message, and what it is asked for by.
    outer: Vec<(i64, String)>,
    /// Why the account that received it cannot be asked.
    refused: Option<&'static str>,
}

fn changed() -> crate::Error {
    Refusal::new(
        "history_source_changed",
        "来源授权或隐私状态已变化，未返回旧内容",
    )
    .into()
}

/// The forwards of the message that was asked about, or None where it has none or cannot be read.
pub(super) async fn asked(conn: &mut SqliteConnection, result: &Value) -> Result<Option<Asked>> {
    if result["center_status"] != "available" {
        return Ok(None);
    }
    let event = result["center_event_id"].as_i64().ok_or("missing centre")?;
    let outer: Vec<(i64, String)> = sqlx::query_as(
        "SELECT CAST(s.key AS INTEGER),coalesce(json_extract(s.value,'$.reference'),'')
         FROM events e,json_each(e.envelope,'$.segments') s WHERE e.id=?
          AND json_extract(s.value,'$.type')='media' AND json_extract(s.value,'$.kind')='forward'
         ORDER BY CAST(s.key AS INTEGER)",
    )
    .bind(event)
    .fetch_all(&mut *conn)
    .await?;
    if outer.is_empty() {
        return Ok(None);
    }
    let (stage, platform): (String, String) = sqlx::query_as(
        "SELECT e.bot_stage,a.platform FROM events e JOIN assignments s ON s.id=e.bot_stage
         JOIN accounts a ON a.id=s.account_id WHERE e.id=?",
    )
    .bind(event)
    .fetch_one(&mut *conn)
    .await?;
    let refused = if platform != "qq" {
        Some("forward_unsupported")
    } else if !crate::ingress::group_recovery::receives(conn, &stage).await? {
        Some("forward_presence_unavailable")
    } else {
        None
    };
    Ok(Some(Asked {
        event,
        stage,
        outer,
        refused,
    }))
}

/// Asks the platform with no transaction open, numbers the files that were found, and puts what was read on the row of
/// the message. It fails when the message went in the meantime.
pub(super) async fn read(
    store: &Store,
    hub: &Hub,
    (exec, actor): (&str, &str),
    asked: Asked,
    result: &mut Value,
) -> Result<()> {
    let Asked {
        event,
        stage,
        outer,
        refused,
    } = asked;
    let refused = refused.or_else(|| {
        hub.session(&stage)
            .is_none()
            .then_some("forward_presence_unavailable")
    });
    let mut found: BTreeMap<&str, std::result::Result<Vec<Node>, &str>> = BTreeMap::new();
    for (_, locator) in outer
        .iter()
        .take(MOST)
        .filter(|(_, l)| !l.trim().is_empty())
    {
        found.insert(locator, Err(refused.unwrap_or("forward_read_failed")));
    }
    if refused.is_none() {
        let locators: Vec<&str> = found.keys().copied().collect();
        let mut asking = Vec::with_capacity(locators.len());
        for locator in &locators {
            asking.push(hub.forward(&stage, locator));
        }
        let answers = join_all(asking).await;
        for (locator, answer) in locators.into_iter().zip(answers) {
            match answer {
                Ok(nodes) => {
                    found.insert(locator, Ok(nodes));
                }
                Err(error) => {
                    eprintln!(
                        "{}",
                        json!({"notice":"forward read failed","event":event,"error":crate::said(&*error)})
                    );
                }
            }
        }
    }
    let mut views: BTreeMap<&str, Value> = BTreeMap::new();
    if found.values().any(std::result::Result::is_ok) {
        let files: Vec<Observed> = found
            .values()
            .flatten()
            .flatten()
            .flat_map(|node| node.files.iter().map(|file| file.observed.clone()))
            .collect();
        let slots = store
            .write(Mutation::History(Box::new(Change::Forwards {
                exec: exec.into(),
                actor: actor.into(),
                event,
                files,
            })))
            .await?;
        let mut slots = slots.as_array().into_iter().flatten();
        for (locator, nodes) in &found {
            let Ok(nodes) = nodes else { continue };
            let messages = nodes
                .iter()
                .map(|node| view(node, &mut slots))
                .collect::<Result<Vec<_>>>()?;
            views.insert(locator, json!(messages));
        }
    }
    let groups: Vec<Value> = outer
        .iter()
        .enumerate()
        .map(|(index, (segment, locator))| {
            if locator.trim().is_empty() {
                return json!({"segment":segment,"error":"forward_locator_missing"});
            }
            if index < MOST
                && let Some(messages) = views.get(locator.as_str())
            {
                return json!({"segment":segment,"messages":messages});
            }
            let error = refused.unwrap_or("forward_read_failed");
            json!({"segment":segment,"error":error})
        })
        .collect();
    let row = result["events"]
        .as_array_mut()
        .into_iter()
        .flatten()
        .find(|row| row["event_id"] == event)
        .ok_or("missing centre")?;
    row["forwards"] = json!(groups);
    Ok(())
}

/// One message of a forward as the model reads it.
fn view<'a>(node: &Node, slots: &mut impl Iterator<Item = &'a Value>) -> Result<Value> {
    let mut out = Map::new();
    if !node.author.is_empty() {
        out.insert("author_name".into(), json!(node.author));
    }
    if let Some(at) = node.time {
        out.insert(
            "occurred_at".into(),
            super::rows::timestamp(Some(at.saturating_mul(1000)))?,
        );
    }
    if !node.text.is_empty() {
        out.insert("content".into(), json!(node.text));
    }
    let mut files = Vec::with_capacity(node.files.len());
    for file in &node.files {
        let mut item = file.facts.clone();
        let slot = slots.next().ok_or("missing file number")?;
        item.insert("attachment".into(), slot.clone());
        item.insert("kind".into(), json!(file.observed.kind));
        files.push(Value::Object(item));
    }
    if !files.is_empty() {
        out.insert("attachments".into(), json!(files));
    }
    if node.nested > 0 {
        out.insert("nested_forwards".into(), json!(node.nested));
    }
    Ok(Value::Object(out))
}

/// The writer's part. A message erased, recalled or closed to this reader since is no longer there to number for.
pub(crate) async fn number(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    event: i64,
    files: &[Observed],
) -> Result<Value> {
    let scope = reach(conn, exec, actor).await?;
    let there: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM history_public_events WHERE event=? AND entry IN(SELECT value FROM json_each(?)))",
    )
    .bind(event)
    .bind(serde_json::to_string(&scope.entries)?)
    .fetch_one(&mut *conn)
    .await?;
    if !there {
        return Err(changed());
    }
    Ok(json!(observe(conn, event, files).await?))
}

/// What the row of the message kept of its forwards, where upstream has it: beside the messages.
pub(super) fn lift(result: &mut Value) {
    let groups = result["events"]
        .as_array_mut()
        .into_iter()
        .flatten()
        .find_map(|row| row.as_object_mut()?.remove("forwards"));
    if let Some(groups) = groups {
        result["forwards"] = groups;
    }
}

/// No forward was read: the first reason is the reason of the whole call, which keeps what it did read (upstream
/// `services/agent_tools.py`, `failed`).
pub(super) fn fail(result: &mut Value) {
    let Some(groups) = result["forwards"].as_array() else {
        return;
    };
    if groups.iter().any(|group| group.get("error").is_none()) {
        return;
    }
    let Some(error) = groups.first().and_then(|group| group["error"].as_str()) else {
        return;
    };
    let message = match error {
        "forward_presence_unavailable" => "接收这条转发的原账号当前不可用，未读取转发内容",
        "forward_unsupported" => "该消息所在平台连接不提供合并转发读取",
        "forward_locator_missing" => "这条转发缺少平台定位信息，无法读取",
        _ => "平台没有返回这份合并转发的内容",
    };
    let error = json!(error);
    result["ok"] = json!(false);
    result["error"] = error;
    result["message"] = json!(message);
}
