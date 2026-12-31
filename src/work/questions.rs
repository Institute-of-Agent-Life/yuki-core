use super::{mailbox, tree};
use crate::{
    Result,
    ingress::admit::{Frame, Segment},
};
use serde_json::json;
use sqlx::{Row, SqliteConnection};

pub(super) async fn register(conn: &mut SqliteConnection, work: &str, exec: &str) -> Result<()> {
    // Bind the latest actual Social question from this execution, not an unconfirmed plan or a forwarded locator.
    sqlx::query("INSERT INTO work_user_questions(work,execution,generation,source_event,outbound) SELECT ?1,t.execution,t.window,coalesce((SELECT m.event FROM work_request_marks m JOIN work_proposals p ON p.logical=m.logical WHERE p.execution=t.execution AND p.kind='need_input' ORDER BY p.rowid DESC LIMIT 1),
      (SELECT since_event FROM work_waits WHERE work=?1 AND state='armed'),0),
      (SELECT o.id FROM social_outbound o JOIN operations c ON c.namespace=o.namespace AND c.operation_id=o.child AND c.state='confirmed' WHERE o.namespace=t.execution AND (o.entry=t.conversation OR EXISTS (
        SELECT 1 FROM personal_send_moves p JOIN personal_work_moves m ON m.id=p.location
         WHERE p.execution=o.namespace AND p.operation=coalesce(c.parent,c.operation_id) AND m.destination=o.entry
         AND NOT EXISTS(SELECT 1 FROM personal_work_moves n WHERE n.previous=m.id)))
       AND o.locator IS NOT NULL AND NOT o.recalled AND o.body!='{}' ORDER BY o.id DESC LIMIT 1) FROM main_turns t WHERE t.execution=?2 ON CONFLICT(work) DO UPDATE SET execution=excluded.execution,generation=excluded.generation,source_event=excluded.source_event,outbound=excluded.outbound")
        .bind(work).bind(exec).execute(&mut *conn).await?;
    let events:Vec<i64>=sqlx::query_scalar("SELECT e.id FROM events e JOIN accepted_sources a ON a.event_id=e.id JOIN work_user_questions q ON q.work=? AND e.id>q.source_event JOIN work_nodes w ON w.id=q.work AND NOT EXISTS(SELECT 1 FROM limited_inputs WHERE event=e.id) AND NOT EXISTS(SELECT 1 FROM stops_waiting stop WHERE stop.entry=e.entry_id AND stop.event<e.id) AND NOT EXISTS(SELECT 1 FROM message_readings WHERE event=e.id AND ask!='chat') AND e.entry_id=coalesce(
        (SELECT m.destination FROM personal_work_moves m WHERE m.work=w.root
         AND NOT EXISTS(SELECT 1 FROM personal_work_moves newer WHERE newer.previous=m.id)), w.entry)
       ORDER BY e.id").bind(work).fetch_all(&mut *conn).await?;
    for event in events {
        if route(conn, event, None).await? {
            break;
        }
    }
    Ok(())
}
pub(super) async fn parent_question(
    conn: &mut SqliteConnection,
    work: &str,
    exec: &str,
    key: &str,
    text: &str,
) -> Result<Option<serde_json::Value>> {
    let row=sqlx::query("SELECT p.id,p.status,p.owner_execution,EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=p.id) AS suspended FROM work_nodes w JOIN work_nodes p ON p.id=w.parent WHERE w.id=?").bind(work).fetch_optional(&mut *conn).await?;
    let Some(row) = row else { return Ok(None) };
    let parent: String = row.try_get("id")?;
    let id = mailbox::put(conn, &parent, exec, key, "question", text, None).await?;
    let status: String = row.try_get("status")?;
    if matches!(status.as_str(), "completed" | "cancelled" | "failed") {
        return Ok(Some(
            json!({"work_id":parent,"message_id":id.to_string(),"parent_state":"terminal","wait":false}),
        ));
    }
    let suspended: bool = row.try_get("suspended")?;
    if !suspended {
        let active:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_runs r JOIN executions x ON x.id=r.execution WHERE r.work=? AND x.state IN('pending','running') AND NOT x.cancelled)").bind(&parent).fetch_one(&mut *conn).await?;
        if !active {
            sqlx::query("UPDATE work_waits SET state='cancelled' WHERE work=? AND state='armed'")
                .bind(&parent)
                .execute(&mut *conn)
                .await?;
            tree::wake(
                conn,
                &parent,
                row.try_get("owner_execution")?,
                &format!("question:{id}"),
            )
            .await?;
        }
    }
    Ok(Some(
        json!({"work_id":parent,"message_id":id.to_string(),"parent_state":if row.try_get::<bool,_>("suspended")?{"suspended"}else{"live"},"wait":true}),
    ))
}
pub async fn route(
    conn: &mut SqliteConnection,
    event: i64,
    explicit: Option<&str>,
) -> Result<bool> {
    let e=sqlx::query("SELECT e.envelope,e.entry_id,e.bot_stage,e.raw_actor,a.platform FROM events e JOIN accepted_sources s ON s.event_id=e.id JOIN accounts a ON a.id=e.account_id WHERE e.id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)").bind(event).fetch_one(&mut *conn).await?;
    let platform: String = e.try_get("platform")?;
    if !matches!(platform.as_str(), "qq" | "app" | "acp") {
        return Ok(false);
    }
    let frame: Frame = serde_json::from_str(e.try_get("envelope")?)?;
    let reply = frame.segments.iter().find_map(|s| {
        if let Segment::Reply { native_id, .. } = s {
            Some(native_id.as_str())
        } else {
            None
        }
    });
    if platform == "qq" && (reply.is_none() || explicit.is_some()) {
        return Ok(false);
    }
    let q=sqlx::query("SELECT n.id,n.entry,q.execution,q.outbound FROM work_user_questions q JOIN work_nodes n ON n.id=q.work JOIN persons owner ON owner.enabled AND owner.id=coalesce((SELECT notice.target_person FROM notification_publications notice WHERE notice.origin=n.principal AND notice.target_space IS NULL),n.principal) JOIN persons sender ON sender.id=?1 AND sender.enabled WHERE n.goal IS NOT NULL AND n.status='need_input' AND q.source_event<?2 AND q.generation=coalesce((SELECT generation FROM main_windows WHERE conversation=n.entry),1) AND coalesce(owner.current_root,owner.id)=coalesce(sender.current_root,sender.id)
     AND ((NOT EXISTS(SELECT 1 FROM personal_work_moves m WHERE m.work=n.root)
         AND ((?3 IS NULL AND n.entry=?4) OR (n.id=?3 AND ?5 IN('app','acp'))))
        OR EXISTS(SELECT 1 FROM personal_work_moves m
          JOIN entries dst ON dst.id=m.destination AND dst.closed_at IS NULL
          JOIN assignments a ON a.id=dst.actor_stage AND a.status='active'
          JOIN assignments b ON b.id=dst.bot_stage AND b.status='active'
          WHERE m.work=n.root AND m.destination=?4 AND m.event<?2 AND (?3 IS NULL OR ?3=n.id)
          AND NOT EXISTS(SELECT 1 FROM personal_work_moves newer WHERE newer.previous=m.id)
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=m.event)
          AND m.generation=coalesce((SELECT generation FROM main_windows WHERE conversation=dst.id),1)
          AND (q.outbound IS NULL OR EXISTS(SELECT 1 FROM personal_live_deliveries ack
              WHERE ack.id=q.outbound AND ack.entry=dst.id AND ack.event>m.event)))) AND NOT EXISTS(SELECT 1 FROM work_suspensions WHERE work=n.id)
     AND (?5!='qq' OR EXISTS(SELECT 1 FROM social_outbound last JOIN operations last_op ON last_op.namespace=last.namespace AND last_op.operation_id=last.child JOIN social_outbound part ON part.namespace=last.namespace AND part.entry=last.entry AND part.stage=last.stage JOIN operations part_op ON part_op.namespace=part.namespace AND part_op.operation_id=part.child WHERE last.id=q.outbound AND part_op.parent=last_op.parent AND part_op.state='confirmed' AND part.stage=?6 AND part.locator=?7 AND NOT part.recalled AND part.body!='{}')) ORDER BY q.rowid DESC LIMIT 1")
        .bind(e.try_get::<String,_>("raw_actor")?).bind(event).bind(explicit).bind(e.try_get::<String,_>("entry_id")?).bind(&platform).bind(e.try_get::<String,_>("bot_stage")?).bind(reply).fetch_optional(&mut *conn).await?;
    let Some(q) = q else { return Ok(false) };
    let work: String = q.try_get("id")?;
    let manager: String = q.try_get("execution")?;
    crate::runtime::effects::authorize_resume(conn, &manager).await?;
    let key = format!("human-answer:{event}");
    let text = crate::runtime::main::event_text(e.try_get("envelope")?)?;
    let mail = mailbox::put(conn, &work, &manager, &key, "human_answer", &text, None).await?;
    bind_answer(conn, &work, mail, event).await?;
    // The answer is what the Work goes on with, whatever else it waited for.
    sqlx::query("UPDATE work_waits SET state='cancelled' WHERE work=? AND state='armed'")
        .bind(&work)
        .execute(&mut *conn)
        .await?;
    let wake = tree::wake(conn, &work, &manager, &key).await?;
    sqlx::query("INSERT OR IGNORE INTO main_dependencies VALUES(?,?)")
        .bind(wake)
        .bind(event)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT OR IGNORE INTO work_wait_routed VALUES(?,?)")
        .bind(event)
        .bind(&work)
        .execute(&mut *conn)
        .await?;
    sqlx::query("DELETE FROM work_user_questions WHERE work=?")
        .bind(work)
        .execute(conn)
        .await?;
    Ok(true)
}

pub(crate) async fn explicit(conn: &mut SqliteConnection, event: i64, work: &str) -> Result<()> {
    if sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT 1 FROM work_explicit_answers WHERE event=?)",
    )
    .bind(event)
    .fetch_one(&mut *conn)
    .await?
    {
        return Ok(());
    }
    let allowed:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM events e JOIN accounts a ON a.id=e.account_id WHERE e.id=? AND a.platform IN('app','acp'))").bind(event).fetch_one(&mut *conn).await?;
    if !allowed {
        return Err("explicit Work replies require an authenticated App or ACP origin".into());
    }
    let matched = route(conn, event, Some(work)).await?;
    sqlx::query("INSERT INTO work_explicit_answers VALUES(?,?,?)")
        .bind(event)
        .bind(work)
        .bind(matched)
        .execute(conn)
        .await?;
    Ok(())
}

/// Bind the answer and the actual acknowledged question before consuming the waiting row.
pub(super) async fn bind_answer(
    conn: &mut SqliteConnection,
    work: &str,
    mail: i64,
    event: i64,
) -> Result<()> {
    sqlx::query(
        "INSERT OR IGNORE INTO work_wait_mail(mail,source_event)
        SELECT ?2,?3 UNION ALL
        SELECT ?2,d.event FROM work_user_questions q
        JOIN personal_live_deliveries d ON d.id=q.outbound AND d.namespace=q.execution
        WHERE q.work=?1",
    )
    .bind(work)
    .bind(mail)
    .bind(event)
    .execute(conn)
    .await?;
    Ok(())
}

/// A registered Work gets the questions answered in that Work, with their public author role.
pub(crate) async fn resume_history(
    conn: &mut SqliteConnection,
    exec: &str,
) -> Result<Vec<serde_json::Value>> {
    let rows = sqlx::query(
        "SELECT DISTINCT d.id,d.event,d.body FROM work_runs r
        JOIN work_nodes w ON w.id=r.work
        JOIN work_mail m ON m.work=r.work AND m.kind='human_answer' AND m.body IS NOT NULL
        JOIN work_wait_mail link ON link.mail=m.id
        JOIN personal_live_deliveries d ON d.event=link.source_event AND (d.entry=w.entry OR EXISTS(
            SELECT 1 FROM personal_work_moves dest WHERE dest.work=w.root AND dest.destination=d.entry
            AND dest.event<d.event AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=dest.event)))
        JOIN work_runs sender ON sender.execution=d.namespace AND sender.work=r.work
        WHERE r.execution=? AND NOT EXISTS(SELECT 1 FROM history_items h JOIN compact_views v ON v.execution=r.execution AND v.entry=h.entry
            WHERE h.outbound=d.id AND (h.id<=(SELECT j.last_item FROM compact_jobs j WHERE j.id=v.checkpoint)
             OR EXISTS(SELECT 1 FROM compact_view_items i WHERE i.execution=v.execution AND i.item=h.id AND i.message IS NOT NULL)))
        ORDER BY d.id",
    )
    .bind(exec)
    .fetch_all(&mut *conn)
    .await?;
    let mut messages = Vec::new();
    for row in rows {
        let content = crate::history::outbound_text(row.try_get("body")?)?;
        if !content.is_empty() {
            sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
                .bind(exec)
                .bind(row.try_get::<i64, _>("event")?)
                .execute(&mut *conn)
                .await?;
            messages.push(json!({"role":"assistant","content":content}));
        }
    }
    Ok(messages)
}

/// The canonical event from a live Social receipt, never a raw locator, an
/// inbound question or an unconfirmed part of a send. Bind the original
/// conversation and window even when the same user holds several Works.
pub(super) async fn owns(conn: &mut SqliteConnection, wait: &str, event: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(
            SELECT 1 FROM work_waits w JOIN work_nodes n ON n.id=w.work
            JOIN work_runs r ON r.work=w.work
            JOIN main_turns t ON t.execution=r.execution AND t.window=w.generation
            JOIN personal_live_deliveries d ON d.namespace=r.execution AND d.entry=n.entry
            JOIN operations o ON o.namespace=d.namespace AND o.operation_id=d.child AND o.state='confirmed'
            WHERE w.id=?1 AND d.event=?2 AND d.locator IS NOT NULL
              AND w.generation=coalesce((SELECT generation FROM main_windows WHERE conversation=n.entry),1)
        )",
    )
    .bind(wait)
    .bind(event)
    .fetch_one(conn)
    .await?)
}

/// A reply may have arrived between the question and the model asking to wait.
/// Recheck ownership and liveness when matching, without trusting a sender
/// label, a quote on a different bot or a new assignment of an old account.
/// The second value tells whether the Work's own person answered.
pub(super) async fn answer(
    conn: &mut SqliteConnection,
    wait: &str,
    question: &str,
) -> Result<Option<(i64, bool)>> {
    if !owns(conn, wait, question).await? {
        return Ok(None);
    }
    Ok(sqlx::query_as(
        "WITH asked AS (
            SELECT m.value ->> '$.data.qq' AS native
            FROM personal_live_deliveries d, json_each(
                CASE WHEN json_type(d.body,'$.message')='array'
                     THEN json_extract(d.body,'$.message') ELSE '[]' END) m
            WHERE d.event=?2 AND json_extract(m.value,'$.type')='at'
        )
        SELECT e.id,coalesce(author.current_root,author.id)=coalesce(owner.current_root,owner.id)
        FROM work_waits w JOIN work_nodes n ON n.id=w.work
        JOIN personal_live_deliveries d ON d.event=?2 AND d.entry=n.entry
        JOIN entries dest ON dest.id=d.entry AND dest.closed_at IS NULL
        JOIN assignments bot ON bot.id=d.stage AND bot.status='active'
        JOIN accounts receiver ON receiver.id=bot.account_id
        JOIN events e ON e.entry_id=d.entry AND e.bot_stage=d.stage AND e.id>d.event
        JOIN accepted_sources ok ON ok.event_id=e.id
        JOIN assignments a ON a.id=e.actor_stage AND a.status='active' AND a.kind='person'
        JOIN accounts sender ON sender.id=a.account_id AND sender.platform=receiver.platform
             AND sender.namespace=receiver.namespace
        JOIN persons author ON author.id=e.raw_actor AND author.enabled
        JOIN persons owner ON owner.enabled AND owner.id=coalesce((SELECT notice.target_person FROM notification_publications notice WHERE notice.origin=n.principal AND notice.target_space IS NULL),n.principal)
        WHERE w.id=?1 AND json_extract(e.envelope,'$.kind')='message'
          AND NOT EXISTS(SELECT 1 FROM limited_inputs WHERE event=e.id)
          AND NOT EXISTS(SELECT 1 FROM stops_waiting stop WHERE stop.entry=e.entry_id AND stop.event<e.id)
          AND NOT EXISTS(SELECT 1 FROM memory_command_events WHERE event=e.id)
          AND NOT EXISTS(SELECT 1 FROM message_readings WHERE event=e.id AND ask!='chat')
          AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)
          AND NOT EXISTS(SELECT 1 FROM work_wait_routed wr WHERE wr.work=w.work AND wr.event=e.id)
          AND EXISTS(SELECT 1 FROM json_each(e.envelope,'$.segments') s
                     WHERE json_extract(s.value,'$.type')='reply'
                       AND json_extract(s.value,'$.native_id')=d.locator)
          AND CASE WHEN dest.scope='private' THEN dest.actor_stage=e.actor_stage
                   WHEN EXISTS(SELECT 1 FROM asked) THEN EXISTS(
                       SELECT 1 FROM asked WHERE native=sender.native AND
                           (a.started_at IS NULL OR a.started_at<=d.observed_at))
                   ELSE coalesce(author.current_root,author.id)=coalesce(owner.current_root,owner.id)
              END
        ORDER BY e.id LIMIT 1",
    )
    .bind(wait)
    .bind(question)
    .fetch_optional(conn)
    .await?)
}
