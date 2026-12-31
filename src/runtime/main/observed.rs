//! What a group says while one of its turns runs. Before the turn's next request it reads the new messages, and an
//! ordinary one that waits for its own answer becomes an input of this turn (upstream
//! `services/main_agent_turns.py`, `observation_boundary`).
use crate::{
    Result,
    ingress::{addressed, admit},
};
use sqlx::SqliteConnection;

/// Take the waiting messages of the group into `exec`, if it is about to ask the model again after a batch of calls
/// and has no Work. The turn keeps its own message, person and rights. A message said to the Bot, one this turn has
/// already read as talk, and one whose sender may no longer be answered keep their own turn.
pub(super) async fn join(conn: &mut SqliteConnection, exec: &str) -> Result<()> {
    let turn: Option<(String, i64, i64)> = sqlx::query_as(
        "SELECT t.conversation,t.window,t.rowid FROM main_turns t JOIN executions x ON x.id=t.execution
         JOIN entries d ON d.id=t.conversation AND d.scope='group' AND d.closed_at IS NULL
         JOIN main_windows w ON w.conversation=t.conversation AND w.generation=t.window
         JOIN model_tool_intents last ON last.logical=(SELECT id FROM model_requests WHERE activation='main:'||x.id ORDER BY ordinal DESC LIMIT 1)
         WHERE x.id=? AND x.state='running' AND NOT x.cancelled AND x.source IS NOT NULL AND x.origin IS NULL AND x.work_id IS NULL
          AND NOT EXISTS(SELECT 1 FROM compact_manual WHERE execution=x.id)
         GROUP BY t.execution HAVING count(*)=count(last.paired_receipt)",
    )
    .bind(exec)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((entry, window, place)) = turn else {
        return Ok(());
    };
    if !crate::settings::stored::of_entry(conn, &entry)
        .await?
        .conversation
        .auto_reply
    {
        return Ok(());
    }
    let waiting: Vec<String> = sqlx::query_scalar(
        "SELECT x.id FROM main_turns t JOIN executions x ON x.id=t.execution
         WHERE t.conversation=?1 AND t.window=?2 AND t.rowid>?3 AND x.state='pending' AND NOT x.cancelled
          AND x.source IS NOT NULL AND x.origin IS NULL AND x.work_id IS NULL
          AND NOT EXISTS(SELECT 1 FROM activations WHERE execution=x.id)
          AND NOT EXISTS(SELECT 1 FROM compact_manual WHERE execution=x.id)
          AND NOT EXISTS(SELECT 1 FROM main_inputs i JOIN exec_public_tails o
           ON o.execution=?4 AND o.first_event=i.event AND o.last_event=i.event WHERE i.execution=x.id)
          AND NOT EXISTS(SELECT 1 FROM main_inputs i JOIN history_items h ON h.source_event=i.event
           JOIN compact_view_items v ON v.item=h.id AND v.execution=?4 WHERE i.execution=x.id)
         ORDER BY t.rowid",
    )
    .bind(&entry)
    .bind(window)
    .bind(place)
    .bind(exec)
    .fetch_all(&mut *conn)
    .await?;
    for other in waiting {
        if !ordinary(conn, &other).await? {
            continue;
        }
        for statement in [
            "INSERT OR IGNORE INTO main_dependencies SELECT ?1,event FROM main_dependencies WHERE execution=?2",
            "UPDATE main_inputs SET execution=?1 WHERE execution=?2",
        ] {
            sqlx::query(statement)
                .bind(exec)
                .bind(&other)
                .execute(&mut *conn)
                .await?;
        }
        // It never began: as with a private message that joins, one execution answers both.
        for statement in [
            "DELETE FROM main_dependencies WHERE execution=?",
            "DELETE FROM main_quiet_turns WHERE execution=?",
            "DELETE FROM budget_members WHERE execution=?",
            "DELETE FROM root_tool_budgets WHERE root=?",
            "DELETE FROM root_budgets WHERE root=?",
            "DELETE FROM main_turns WHERE execution=?",
            "DELETE FROM executions WHERE id=?",
        ] {
            sqlx::query(statement)
                .bind(&other)
                .execute(&mut *conn)
                .await?;
        }
    }
    Ok(())
}

/// After a batch of calls, a Work whose turn holds the group lets the first message said to Yuki since be answered: it
/// is queued, and goes on where it was once that turn is over (upstream `_yield_after_pairing`).
pub(super) async fn give_way(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    let waiting: Vec<(String, String)> = sqlx::query_as(
        "SELECT x.id,e.envelope FROM main_turns own JOIN work_runs r ON r.execution=own.execution AND r.kind='accept'
         JOIN work_nodes w ON w.id=r.work AND w.parent IS NULL AND w.status='active'
         JOIN entries d ON d.id=own.conversation AND d.scope='group'
         JOIN main_turns t ON t.conversation=own.conversation AND t.rowid>own.rowid
         JOIN executions x ON x.id=t.execution JOIN events e ON e.id=x.source
         WHERE own.execution=?1 AND x.state='pending' AND NOT x.cancelled AND x.origin IS NULL AND x.work_id IS NULL
         ORDER BY t.rowid",
    )
    .bind(exec)
    .fetch_all(&mut *conn)
    .await?;
    for (turn, envelope) in waiting {
        if !addressed::stored(conn, &envelope).await? {
            continue;
        }
        for statement in [
            "INSERT INTO work_yields VALUES(?1,?2) ON CONFLICT(execution) DO UPDATE SET turn=excluded.turn",
            "UPDATE work_nodes SET status='queued' WHERE ?2<>'' AND id=(SELECT work FROM work_runs WHERE execution=?1)",
        ] {
            sqlx::query(statement)
                .bind(exec)
                .bind(&turn)
                .execute(&mut *conn)
                .await?;
        }
        return Ok(true);
    }
    Ok(false)
}

/// Whether every message of the turn is open talk that may still be answered.
async fn ordinary(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    let events: Vec<i64> = sqlx::query_scalar("SELECT event FROM main_inputs WHERE execution=?")
        .bind(exec)
        .fetch_all(&mut *conn)
        .await?;
    for event in &events {
        let Ok(proof) = admit::validate_claim(conn, *event).await else {
            return Ok(false);
        };
        let frame: admit::Frame = serde_json::from_value(proof["envelope"].clone())?;
        if addressed::is(conn, &frame).await? {
            return Ok(false);
        }
    }
    Ok(!events.is_empty())
}

/// What was said in the group, to Yuki or not, since the turn's own message and is not in it yet, as (event, line):
/// the messages its history would show it, commands among them. What came after a stop that has not been carried out is
/// left out. So is what another turn of hers wrote there, under her own name (upstream `reference_message`). Nothing is
/// marked: the request that carries it may not go out.
pub(super) async fn read(
    conn: &mut SqliteConnection,
    exec: &str,
    zone: &str,
) -> Result<Vec<(i64, String)>> {
    let events: Vec<(i64, Option<i64>)> = sqlx::query_as(
        "SELECT e.id AS event,NULL AS posted FROM main_turns t JOIN executions x ON x.id=t.execution
         JOIN entries d ON d.id=t.conversation AND d.scope='group'
         JOIN main_windows w ON w.conversation=t.conversation AND w.generation=t.window
         LEFT JOIN work_talk k ON k.execution=x.id
         JOIN events e ON e.entry_id=t.conversation AND e.id>coalesce(x.source,k.after_event)
         JOIN history_items h ON h.source_event=e.id AND h.visible
         WHERE x.id=?1 AND (x.origin IS NULL OR k.execution IS NOT NULL) AND json_extract(e.envelope,'$.kind')='message'
          AND NOT EXISTS(SELECT 1 FROM main_inputs WHERE execution=x.id AND event=e.id)
          AND NOT EXISTS(SELECT 1 FROM exec_public_tails WHERE execution=x.id AND first_event=e.id AND last_event=e.id)
          AND NOT EXISTS(SELECT 1 FROM compact_view_items v WHERE v.execution=x.id AND v.item=h.id)
          AND h.id>coalesce((SELECT j.last_item FROM compact_views c JOIN compact_jobs j ON j.id=c.checkpoint WHERE c.execution=x.id),0)
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)
          AND NOT EXISTS(SELECT 1 FROM stops_waiting s WHERE s.entry=t.conversation AND s.event<e.id)
         UNION ALL
         SELECT o.event,h.id FROM main_turns t JOIN executions x ON x.id=t.execution
         JOIN entries d ON d.id=t.conversation AND d.scope='group'
         JOIN main_windows w ON w.conversation=t.conversation AND w.generation=t.window
         LEFT JOIN work_talk k ON k.execution=x.id
         JOIN personal_live_deliveries o ON o.entry=t.conversation AND o.event>coalesce(x.source,k.after_event) AND o.namespace<>x.id
         JOIN history_items h ON h.outbound=o.id AND h.visible
         WHERE x.id=?1 AND (x.origin IS NULL OR k.execution IS NOT NULL)
          AND NOT EXISTS(SELECT 1 FROM work_runs a JOIN work_runs b ON b.work=a.work WHERE a.execution=x.id AND b.execution=o.namespace)
          AND NOT EXISTS(SELECT 1 FROM exec_public_tails WHERE execution=x.id AND first_event=o.event AND last_event=o.event)
          AND NOT EXISTS(SELECT 1 FROM compact_view_items v WHERE v.execution=x.id AND v.item=h.id)
          AND h.id>coalesce((SELECT j.last_item FROM compact_views c JOIN compact_jobs j ON j.id=c.checkpoint WHERE c.execution=x.id),0)
          AND NOT EXISTS(SELECT 1 FROM stops_waiting s WHERE s.entry=t.conversation AND s.event<o.event)
         ORDER BY event",
    )
    .bind(exec)
    .fetch_all(&mut *conn)
    .await?;
    let mut said = Vec::with_capacity(events.len());
    for (event, posted) in events {
        let line = match posted {
            Some(item) => crate::context::compact_public::history::posted(conn, item, zone).await?,
            None => Some(crate::context::event::line(conn, event, zone).await?),
        };
        said.extend(line.map(|line| (event, line)));
    }
    Ok(said)
}

/// The lines of the turn's next request in the order they were said: what it overheard and its own new messages, whose
/// whole text is `text`. Where talk stands between them, each part of them is a message of its own.
pub(super) async fn merged(
    conn: &mut SqliteConnection,
    exec: &str,
    text: &str,
    fresh: &[i64],
    said: &[(i64, String)],
    zone: &str,
    audio: Option<&super::audio::Unheard>,
) -> Result<Vec<String>> {
    let parts = runs(fresh, said);
    let whole = parts.iter().filter(|part| part.is_ok()).count() < 2;
    if !whole && let (Some(first), Some(last)) = (fresh.first(), fresh.last()) {
        // The turn keeps its messages as its request has them.
        sqlx::query(
            "DELETE FROM exec_public_tails WHERE execution=? AND first_event=? AND last_event=?",
        )
        .bind(exec)
        .bind(first)
        .bind(last)
        .execute(&mut *conn)
        .await?;
    }
    let mut lines = Vec::with_capacity(parts.len());
    for part in parts {
        lines.push(match part {
            Err(line) => line.to_owned(),
            Ok(_) if whole => text.to_owned(),
            Ok(events) => {
                let own = crate::context::event::trigger(conn, exec, events, zone, audio).await?;
                sqlx::query("INSERT OR IGNORE INTO exec_public_tails(execution,first_event,last_event,message) VALUES(?,?,?,?)")
                    .bind(exec)
                    .bind(events[0])
                    .bind(events[events.len() - 1])
                    .bind(&own)
                    .execute(&mut *conn)
                    .await?;
                own
            }
        });
    }
    Ok(lines)
}
/// The turn's messages, in runs no overheard line stands between, and those lines, by event.
fn runs<'a>(
    mut fresh: &'a [i64],
    said: &'a [(i64, String)],
) -> Vec<std::result::Result<&'a [i64], &'a str>> {
    let mut parts = Vec::new();
    for (event, line) in said {
        let (before, after) = fresh.split_at(fresh.partition_point(|own| own < event));
        if !before.is_empty() {
            parts.push(Ok(before));
        }
        parts.push(Err(line.as_str()));
        fresh = after;
    }
    if !fresh.is_empty() {
        parts.push(Ok(fresh));
    }
    parts
}

/// A Work wakes in a group, or a schedule is due there: what is said there after the first request is new to it, as
/// it is to a turn someone's message began. A worker reads no chat.
pub(super) async fn woken(conn: &mut SqliteConnection, exec: &str) -> Result<()> {
    sqlx::query(
        "INSERT OR IGNORE INTO work_talk SELECT x.id,coalesce((SELECT max(id) FROM events),0) FROM executions x
         JOIN main_turns t ON t.execution=x.id JOIN entries d ON d.id=t.conversation AND d.scope='group'
         WHERE x.id=? AND x.source IS NULL AND (x.source_occurrence IS NOT NULL OR EXISTS(SELECT 1 FROM work_runs r
          JOIN work_nodes w ON w.id=r.work WHERE r.execution=x.id AND r.kind='resume' AND w.parent IS NULL))",
    )
    .bind(exec)
    .execute(conn)
    .await?;
    Ok(())
}

/// The request that carries these lines is reserved in this transaction.
pub(super) async fn sent(
    conn: &mut SqliteConnection,
    exec: &str,
    said: &[(i64, String)],
) -> Result<()> {
    for (event, line) in said {
        // The turn acts for nobody by what was not said to Yuki, so it does not depend on it.
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,event_id FROM accepted_sources WHERE event_id=?2")
            .bind(exec)
            .bind(event)
            .execute(&mut *conn)
            .await?;
        // Her line from another turn goes when what that turn rested on is forgotten, as in the history.
        sqlx::query(
            "INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,e.id FROM personal_deliveries d
             JOIN social_outbound o ON o.id=d.outbound JOIN executions x ON x.id=o.namespace
             JOIN events e ON e.id=x.source OR e.id IN(SELECT event FROM main_dependencies WHERE execution=x.id)
             WHERE d.event=?2 AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)",
        )
        .bind(exec)
        .bind(event)
        .execute(&mut *conn)
        .await?;
        sqlx::query("INSERT OR IGNORE INTO exec_public_tails(execution,first_event,last_event,message) VALUES(?1,?2,?2,?3)")
            .bind(exec)
            .bind(event)
            .bind(line)
            .execute(&mut *conn)
            .await?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::runs;

    #[test]
    fn talk_and_the_turns_own_messages_stand_in_the_order_they_were_said() {
        let said = [(12, "twelve".to_owned()), (15, "fifteen".to_owned())];
        assert_eq!(
            runs(&[11, 13, 14], &said),
            [Ok(&[11][..]), Err("twelve"), Ok(&[13, 14]), Err("fifteen")]
        );
        assert_eq!(runs(&[16], &said[..1]), [Err("twelve"), Ok(&[16][..])]);
        assert_eq!(runs(&[1, 2], &[]), [Ok(&[1, 2][..])]);
    }
}
