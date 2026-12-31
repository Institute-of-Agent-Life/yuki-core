//! What Yuki was asked to do with the session she is speaking in: `session new`, `compact` and `stop` from
//! her tool. A reset inside the turn would cut off its own answer, so the call records the wish with its
//! receipt. A compaction is made before the turn's next request, the others once the turn has ended.
use super::{Caller, Change, Found, catalog, changes, said};
use crate::{
    Result,
    store::{Mutation, Store},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// Turns that ended with something still to be done. No other turn of the conversation starts before it.
pub(crate) const OWED: &str =
    "SELECT w.conversation FROM session_wishes w JOIN executions ended ON ended.id=w.execution
 WHERE w.state='waiting' AND ended.state NOT IN('pending','running')";

/// Record it in the transaction of the call's receipt, and say what will happen.
pub(super) async fn make(
    conn: &mut SqliteConnection,
    who: &Caller,
    found: &Found,
) -> Result<String> {
    let action = found.command.name.as_str();
    if action != "compact" && !found.rest.is_empty() {
        return Err(said(catalog::usage("", found.family, found.command)));
    }
    let made = sqlx::query(
        "INSERT INTO session_wishes(execution,call,action,conversation,generation,since)
         SELECT t.execution,?2,?3,t.conversation,t.window,
          max(x.source,coalesce((SELECT max(event) FROM main_inputs WHERE execution=x.id AND consumed),0))
         FROM main_turns t JOIN executions x ON x.id=t.execution
         WHERE t.execution=?1 AND t.conversation=?4 AND x.source=?5
         ON CONFLICT(execution,call) DO UPDATE SET action=excluded.action",
    )
    .bind(&who.execution)
    .bind(who.call.as_deref())
    .bind(action)
    .bind(&who.entry)
    .bind(who.event)
    .execute(conn)
    .await?
    .rows_affected();
    if made != 1 {
        return Err(said("请在当前会话里自己发消息。"));
    }
    let done = match action {
        "new" => "开始新会话，保留记录和长期记忆",
        "compact" => "压缩当前会话的公共历史",
        _ => "停止这个会话里的任务",
    };
    Ok(format!("本轮说完后将{done}。"))
}

/// Do what the turns that ended have left. One that cannot be done is given up, and holds nothing back.
pub(crate) async fn settle(store: &Store) -> Result<()> {
    let ended: Vec<i64> = sqlx::query_scalar(
        "SELECT w.id FROM session_wishes w JOIN executions x ON x.id=w.execution
         WHERE w.state='waiting' AND x.state NOT IN('pending','running') ORDER BY w.id LIMIT 16",
    )
    .fetch_all(store.readers())
    .await?;
    for id in ended {
        let write =
            |give_up| store.write(Mutation::Command(Box::new(Change::Session(id, give_up))));
        if write(false).await.is_err() {
            write(true).await?;
        }
    }
    Ok(())
}

async fn end(conn: &mut SqliteConnection, id: i64, state: &str) -> Result<()> {
    sqlx::query("UPDATE session_wishes SET state=? WHERE id=? AND state='waiting'")
        .bind(state)
        .bind(id)
        .execute(conn)
        .await?;
    Ok(())
}

/// Settle one in its own transaction. It is done for a turn that completed, while the session is still the one
/// it was asked in, for someone who still may.
pub(super) async fn apply(conn: &mut SqliteConnection, id: i64, give_up: bool) -> Result<()> {
    let row = sqlx::query(
        "SELECT w.execution,w.call,w.action,w.conversation,w.generation,w.since,
          x.state='completed' AND NOT x.cancelled AND w.generation=(SELECT generation FROM main_windows
           WHERE conversation=w.conversation) AS stands
         FROM session_wishes w JOIN executions x ON x.id=w.execution WHERE w.id=? AND w.state='waiting'",
    )
    .bind(id)
    .fetch_optional(&mut *conn)
    .await?;
    let Some(row) = row else { return Ok(()) };
    let action: &str = row.try_get("action")?;
    let stands = row.try_get::<Option<bool>, _>("stands")? == Some(true);
    // A compaction still waiting here found no request to go before.
    if give_up || !stands || action == "compact" {
        return end(conn, id, "dropped").await;
    }
    let who = super::model::caller(conn, row.try_get("execution")?, row.try_get("call")?).await?;
    if who.actor.is_empty() || action == "new" && !who.private && !who.admin {
        return end(conn, id, "dropped").await;
    }
    let entry: &str = row.try_get("conversation")?;
    let generation: i64 = row.try_get("generation")?;
    // The turn that asked has ended, and Work it accepted itself came after the message, so neither is stopped.
    let key = format!("session-{action}:{}", who.source());
    crate::work::management::stop_open(conn, entry, who.event, &key).await?;
    let after = if action == "new" {
        let since: i64 = row.try_get("since")?;
        let next: i64 = sqlx::query_scalar(
            "UPDATE main_windows SET generation=generation+1 WHERE conversation=? RETURNING generation",
        )
        .bind(entry)
        .fetch_one(&mut *conn)
        .await?;
        // What was said since then waits for the new session, and is answered in it.
        sqlx::query(
            "UPDATE main_turns SET window=?1 WHERE conversation=?2 AND window=?3 AND execution IN(
              SELECT x.id FROM executions x WHERE x.source>?4 AND x.state='pending' AND NOT x.cancelled
               AND x.work_id IS NULL AND NOT EXISTS(SELECT 1 FROM compact_views v WHERE v.execution=x.id))",
        )
        .bind(next)
        .bind(entry)
        .bind(generation)
        .bind(since)
        .execute(&mut *conn)
        .await?;
        json!(next)
    } else {
        json!("停止任务")
    };
    let made = changes::Record {
        command: &format!("session {action}"),
        target: entry,
        before: json!(generation),
        after,
        detail: Value::Null,
    };
    changes::record(conn, &who, &made).await?;
    end(conn, id, "done").await
}

/// A compaction this turn was asked for and has not made: its id, the message that asked, and what to keep.
pub(crate) async fn compaction(
    conn: &mut SqliteConnection,
    exec: &str,
) -> Result<Option<(i64, i64, String)>> {
    let row: Option<(i64, i64, String)> = sqlx::query_as(
        "SELECT w.id,x.source,o.payload FROM session_wishes w JOIN executions x ON x.id=w.execution
         JOIN operations o ON o.namespace=w.execution AND o.operation_id=w.call
         WHERE w.execution=? AND w.action='compact' AND w.state='waiting' ORDER BY w.id LIMIT 1",
    )
    .bind(exec)
    .fetch_optional(conn)
    .await?;
    Ok(row.map(|(id, event, payload)| {
        let given: Value = serde_json::from_str(&payload).unwrap_or_default();
        let line = given["command"].as_str().unwrap_or_default();
        let focus = catalog::parse(line).map_or_else(|_| String::new(), |found| found.rest);
        (id, event, focus)
    }))
}

/// The compaction is reserved, or there is nothing to compact.
pub(crate) async fn compacted(conn: &mut SqliteConnection, id: i64, done: bool) -> Result<()> {
    end(conn, id, if done { "done" } else { "dropped" }).await
}
