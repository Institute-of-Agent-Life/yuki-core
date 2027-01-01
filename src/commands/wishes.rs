//! What Yuki was asked to do with the session she is speaking in: `session new`, `compact` and `stop` from
//! her tool. A reset inside the turn would cut off its own answer, so the call records the wish with its
//! receipt. A compaction is made before the turn's next request, the others once the turn has ended.
use super::{Caller, Change, Found, catalog, changes, said};
use crate::{
    Result,
    host::personal::credentials,
    runtime::execution,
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

/// How often one is tried before it is given up. They are one, two, four and eight seconds apart, and other
/// turns of the conversation wait no longer than that.
const TRIES: i64 = 5;

/// Do what the turns that ended have left. One that fails is tried again a few times and then given up, so
/// that it never holds its conversation back for good.
pub(crate) async fn settle(store: &Store) -> Result<()> {
    let ended: Vec<i64> = sqlx::query_scalar(
        "SELECT w.id FROM session_wishes w JOIN executions x ON x.id=w.execution
         WHERE w.state='waiting' AND x.state NOT IN('pending','running') AND w.retry_at<=? ORDER BY w.id LIMIT 16",
    )
    .bind(credentials::now()?)
    .fetch_all(store.readers())
    .await?;
    for id in ended {
        let write = |failed| store.write(Mutation::Command(Box::new(Change::Session(id, failed))));
        if let Err(error) = write(None).await
            && let Err(error) = write(Some(crate::said(error.as_ref()))).await
        {
            eprintln!(
                "session wish {id} could not be put off: {}",
                crate::said(error.as_ref())
            );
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

async fn give_up(conn: &mut SqliteConnection, id: i64, reason: &str) -> Result<()> {
    eprintln!("session wish {id} not done: {reason}");
    sqlx::query(
        "UPDATE session_wishes SET state='dropped',reason=? WHERE id=? AND state='waiting'",
    )
    .bind(reason)
    .bind(id)
    .execute(conn)
    .await?;
    Ok(())
}

async fn put_off(conn: &mut SqliteConnection, id: i64, reason: &str) -> Result<()> {
    let tries: Option<i64> = sqlx::query_scalar(
        "UPDATE session_wishes SET tries=tries+1,retry_at=?+(1<<tries),reason=? WHERE id=? AND state='waiting' RETURNING tries",
    )
    .bind(credentials::now()?)
    .bind(reason)
    .bind(id)
    .fetch_optional(&mut *conn)
    .await?;
    if tries.is_some_and(|tries| tries >= TRIES) {
        give_up(conn, id, reason).await?;
    }
    Ok(())
}

/// The store failed, which says nothing about the wish.
fn passing(error: &super::Failure) -> bool {
    error
        .downcast_ref::<sqlx::Error>()
        .is_some_and(|error| !matches!(error, sqlx::Error::RowNotFound))
}

/// End the ordinary turns a conversation has left in the sessions before this one. A typed compaction answers
/// for itself that its session is over.
pub(crate) async fn leave(conn: &mut SqliteConnection, entry: &str, generation: i64) -> Result<()> {
    sqlx::query(
        "UPDATE executions SET cancelled=1,state='held' WHERE NOT cancelled AND state IN('pending','running')
          AND work_id IS NULL AND origin IS NULL
          AND id IN(SELECT execution FROM main_turns WHERE conversation=? AND window<?)
          AND NOT EXISTS(SELECT 1 FROM compact_manual WHERE execution=executions.id)",
    )
    .bind(entry)
    .bind(generation)
    .execute(conn)
    .await?;
    Ok(())
}

/// Settle one in its own transaction, or put it off when it `failed`. It is done for a turn that completed,
/// while the session is still the one it was asked in, for someone who still may.
pub(super) async fn apply(
    conn: &mut SqliteConnection,
    id: i64,
    failed: Option<&str>,
) -> Result<()> {
    if let Some(reason) = failed {
        return put_off(conn, id, reason).await;
    }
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
    if row.try_get::<Option<bool>, _>("stands")? != Some(true) {
        return give_up(
            conn,
            id,
            "its turn did not complete, or its session is over",
        )
        .await;
    }
    if action == "compact" {
        return give_up(conn, id, "no request came after it").await;
    }
    // Their account, the Bot's and the conversation are still what they were when the turn was allowed.
    let exec: &str = row.try_get("execution")?;
    if let Err(error) = execution::eligible(conn, exec).await {
        if passing(&error) {
            return Err(error);
        }
        return give_up(conn, id, &crate::said(error.as_ref())).await;
    }
    let who = super::model::caller(conn, exec, row.try_get("call")?).await?;
    if who.actor.is_empty() || action == "new" && !who.private && !who.admin {
        return give_up(conn, id, "whoever asked may no longer").await;
    }
    let entry: &str = row.try_get("conversation")?;
    let generation: i64 = row.try_get("generation")?;
    // Upstream (`cancel_in_session`) ends the Work open when this is carried out, the turn's own with it.
    let key = format!("session-{action}:{}", who.source());
    crate::work::management::stop_open(conn, entry, None, &key).await?;
    let after = if action == "new" {
        let since: i64 = row.try_get("since")?;
        let next: i64 = sqlx::query_scalar(
            "UPDATE main_windows SET generation=generation+1 WHERE conversation=? RETURNING generation",
        )
        .bind(entry)
        .fetch_one(&mut *conn)
        .await?;
        // A turn that has not started and holds only what was said since then goes to the new session as it is.
        sqlx::query(
            "UPDATE main_turns SET window=?1 WHERE conversation=?2 AND window=?3 AND execution IN(
              SELECT x.id FROM executions x WHERE x.state='pending' AND NOT x.cancelled AND x.work_id IS NULL
               AND x.source>?4 AND NOT EXISTS(SELECT 1 FROM main_inputs WHERE execution=x.id AND event<=?4)
               AND NOT EXISTS(SELECT 1 FROM compact_views v WHERE v.execution=x.id))",
        )
        .bind(next)
        .bind(entry)
        .bind(generation)
        .bind(since)
        .execute(&mut *conn)
        .await?;
        // Another that ends keeps what came before. What it has not read of the rest is admitted again on its own.
        for table in ["main_dependencies", "main_inputs"] {
            sqlx::query(&format!(
                "DELETE FROM {table} WHERE (execution,event) IN(
                  SELECT i.execution,i.event FROM main_inputs i JOIN executions x ON x.id=i.execution
                   JOIN main_turns t ON t.execution=x.id
                   WHERE t.conversation=?1 AND t.window<?2 AND i.event>?3 AND NOT i.consumed AND i.event<>x.source
                    AND NOT x.cancelled AND x.state IN('pending','running') AND x.work_id IS NULL AND x.origin IS NULL)",
            ))
            .bind(entry)
            .bind(next)
            .bind(since)
            .execute(&mut *conn)
            .await?;
        }
        leave(conn, entry, next).await?;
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
