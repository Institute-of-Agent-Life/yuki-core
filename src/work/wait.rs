use super::{
    handling, mailbox,
    tree::{self, Scope},
};
use crate::{Result, identity::new_id};
use chrono::DateTime;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

/// A Work waits only on a run of its own, or on a delegation it may continue here.
fn not_owned() -> crate::Error {
    super::delegation::Refused::new(
        "waiting_requires_owned_execution",
        "只能等待当前任务自己启动的执行，或本会话这一代里可以续接的委派",
    )
    .into()
}

/// One condition a wait ends on.
#[derive(Clone, Debug, PartialEq)]
pub enum Term {
    /// A run this Work owns, a command of its tree included, finishes.
    Run(String),
    /// A new message arrives in this conversation.
    Message,
    /// A direct reply to a confirmed delivery of this Work.
    Question(String),
    /// So many seconds pass.
    After(f64),
    /// A zoned instant arrives.
    At(String),
    PluginEvent {
        plugin: String,
        event_type: String,
        source: Option<String>,
    },
}
/// A wait: its terms, whether all must hold, and an optional deadline.
#[derive(Clone, Debug)]
pub struct Proposal {
    pub terms: Vec<Term>,
    pub all: bool,
    pub deadline: Option<String>,
}

pub fn clock() -> Result<i64> {
    super::tree::tick()
}
fn instant(v: &str) -> Result<i64> {
    Ok(DateTime::parse_from_rfc3339(v)
        .map_err(|_| "timezone-qualified instant required")?
        .timestamp_millis())
}

async fn terms(conn: &mut SqliteConnection, id: &str) -> Result<Vec<Value>> {
    let rows=sqlx::query("SELECT ordinal,kind,target,detail,due,hit,external_source FROM work_wait_terms WHERE wait=? ORDER BY ordinal").bind(id).fetch_all(conn).await?;
    rows.iter().map(|r|Ok(json!({"ordinal":r.try_get::<i64,_>("ordinal")?,"kind":r.try_get::<String,_>("kind")?,"target":r.try_get::<Option<String>,_>("target")?,"detail":r.try_get::<Option<String>,_>("detail")?,"due_ms":r.try_get::<Option<i64>,_>("due")?,"hit":r.try_get::<Option<String>,_>("hit")?,"external_source":r.try_get::<Option<String>,_>("external_source")?}))).collect()
}
pub async fn status(conn: &mut SqliteConnection, s: &Scope, work: &str) -> Result<Value> {
    tree::authorize(conn, s, work).await?;
    let row=sqlx::query("SELECT id,state,deadline,mode,wake_execution FROM work_waits WHERE work=? ORDER BY rowid DESC LIMIT 1").bind(work).fetch_optional(&mut *conn).await?;
    let Some(row) = row else {
        return Ok(json!({"work_id":work,"state":"none"}));
    };
    let id: String = row.try_get("id")?;
    Ok(
        json!({"work_id":work,"wait_id":id,"state":row.try_get::<String,_>("state")?,"mode":row.try_get::<String,_>("mode")?,"deadline_ms":row.try_get::<Option<i64>,_>("deadline")?,"wake_execution":row.try_get::<Option<String>,_>("wake_execution")?,"conditions":terms(conn,&id).await?}),
    )
}
pub async fn propose(
    conn: &mut SqliteConnection,
    s: &Scope,
    exec: &str,
    op: &str,
    proposal: &Proposal,
) -> Result<Value> {
    let work = s.work.as_deref().ok_or("wait requires the current Work")?;
    tree::authorize(conn, s, work).await?;
    if proposal.terms.is_empty() {
        return Err("wait conditions required".into());
    }
    let mode = if proposal.all { "all" } else { "any" };
    let now = clock()?;
    let deadline = proposal.deadline.as_deref().map(instant).transpose()?;
    let (logical,since,generation):(String,i64,i64)=sqlx::query_as("SELECT i.logical,(SELECT coalesce(max(id),0) FROM events),t.window FROM model_tool_intents i JOIN main_turns t ON t.execution=i.execution WHERE i.execution=? AND i.operation_id=?").bind(exec).bind(op).fetch_one(&mut *conn).await?;
    let id = new_id(conn).await?;
    sqlx::query("INSERT INTO work_waits(id,work,execution,logical,operation,mode,generation,since_event,created,deadline,state,wake_execution) VALUES(?,?,?,?,?,?,?,?,?,?,'proposed',NULL)")
        .bind(&id)
        .bind(work)
        .bind(exec)
        .bind(&logical)
        .bind(op)
        .bind(mode)
        .bind(generation)
        .bind(since)
        .bind(now)
        .bind(deadline)
        .execute(&mut *conn)
        .await?;
    for (ord, term) in proposal.terms.iter().enumerate() {
        // The stored kinds are the durable names earlier waits were written with.
        let (kind, target, detail, due, external_source) = match term {
            Term::After(seconds) => {
                let millis = seconds * 1000.0;
                if !millis.is_finite() || millis.abs() >= i64::MAX as f64 {
                    return Err("time interval overflow".into());
                }
                let due = now
                    .checked_add(millis.ceil() as i64)
                    .ok_or("deadline overflow")?;
                ("time_due", None, None, Some(due), None)
            }
            Term::At(at) => ("time_due", None, None, Some(instant(at)?), None),
            Term::Message => ("conversation", None, None, None, None),
            Term::Question(event) => {
                if !super::questions::owns(conn, &id, event).await? {
                    return Err("wait_question_unavailable".into());
                }
                ("question", Some(event.as_str()), None, None, None)
            }
            Term::Run(key) => {
                if key.is_empty() {
                    return Err("owned run required".into());
                }
                let drawing = crate::model::drawing::of_work(conn, work, key).await?;
                let known:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_nodes w WHERE w.parent=?1 AND (w.id=?2 OR EXISTS(SELECT 1 FROM work_runs r WHERE r.work=w.id AND r.execution=?2)))").bind(work).bind(key).fetch_one(&mut *conn).await?;
                if super::delegation::is_record(conn, key).await? {
                    tree::authorize(conn, s, key).await?;
                    // A peer may observe completion, never the owner's requests.
                    // A read result can be followed into a new round. Keep an
                    // unread terminal visible even if another Work resumes it.
                    let watched = sqlx::query(
                        "INSERT OR IGNORE INTO work_delegation_watches(wait,work,after_mail)
                         SELECT ?1,d.work,coalesce((
                             SELECT max(b.mail) FROM work_result_boundaries b
                             WHERE b.work=d.work AND (w.terminal_operation IS NOT b.terminal_operation
                               OR (d.session IS NOT NULL AND w.status='completed' AND w.parent=?3
                                   AND b.mail<=coalesce((SELECT watermark FROM work_consumption WHERE work=?3),0)))
                         ),0)
                         FROM work_delegations d JOIN work_nodes w ON w.id=d.work
                         JOIN main_turns t ON t.execution=w.owner_execution
                         WHERE d.work=?2 AND t.window=?4 AND (w.parent=?3 OR d.relationship!='observe')",
                    )
                    .bind(&id)
                    .bind(key)
                    .bind(work)
                    .bind(generation)
                    .execute(&mut *conn)
                    .await?;
                    // A second condition on the same record is watched already.
                    if watched.rows_affected() == 0
                        && !sqlx::query_scalar::<_, bool>("SELECT EXISTS(SELECT 1 FROM work_delegation_watches WHERE wait=? AND work=?)")
                            .bind(&id)
                            .bind(key)
                            .fetch_one(&mut *conn)
                            .await?
                    {
                        return Err(not_owned());
                    }
                } else if !known
                    && !drawing
                    && !crate::host::terminal_work::owned(conn, work, key).await?
                {
                    return Err(not_owned());
                }
                if known {
                    super::delegation::refuse_wait(conn, key).await?;
                }
                ("owned_run", Some(key.as_str()), None, None, None)
            }
            Term::PluginEvent {
                plugin,
                event_type,
                source,
            } => {
                if plugin.is_empty() {
                    return Err("plugin ID required".into());
                }
                if event_type.is_empty() {
                    return Err("plugin event type required".into());
                }
                if source.as_ref().is_some_and(|v| v.chars().count() > 128) {
                    return Err("invalid plugin external-source filter".into());
                }
                let eligible:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM host_installations i WHERE i.plugin=?1 AND i.enabled AND (
                    EXISTS(SELECT 1 FROM json_each(i.grants) WHERE value='gateway.inbound') OR
                    EXISTS(SELECT 1 FROM host_notification_policies p JOIN notification_target_scope target ON target.plugin=p.plugin
                      WHERE p.plugin=i.plugin AND p.revision=i.revision AND json_extract(p.body,'$.agent') AND target.entry=?2)))")
                    .bind(plugin).bind(&s.entry).fetch_one(&mut *conn).await?;
                if !eligible {
                    return Err("event producer not installed for this original scope".into());
                }
                (
                    "plugin_event",
                    Some(plugin.as_str()),
                    Some(event_type.as_str()),
                    None,
                    source.as_deref(),
                )
            }
        };
        sqlx::query(
            "INSERT INTO work_wait_terms(wait,ordinal,kind,target,detail,due,external_source) VALUES(?,?,?,?,?,?,?)",
        )
        .bind(&id)
        .bind(i64::try_from(ord)?)
        .bind(kind)
        .bind(target)
        .bind(detail)
        .bind(due)
        .bind(external_source)
        .execute(&mut *conn)
        .await?;
    }
    status(conn, s, work).await
}

/// The first message a wait for one ends on, and how its hit names it. What is said to Yuki keeps its own turn, so it
/// counts once that turn has it; open talk of a group is taken by the Work (upstream `match_input`). Anybody's message
/// counts. A quote of what Yuki said in a private chat is an answer to that, and an App's or ACP's message reaches a
/// Work only as the answer to its user.
async fn first_message(conn: &mut SqliteConnection, wait: &str) -> Result<Option<(i64, String)>> {
    let said: Vec<(i64, String, bool, bool)> = sqlx::query_as(
        "SELECT e.id,e.envelope,d.scope='private',EXISTS(SELECT 1 FROM main_inputs WHERE event=e.id)
         FROM work_waits w JOIN work_nodes n ON n.id=w.work JOIN entries d ON d.id=n.entry AND d.closed_at IS NULL
         JOIN events e ON e.entry_id=n.entry AND e.id>w.since_event JOIN accepted_sources s ON s.event_id=e.id
         JOIN accounts c ON c.id=e.account_id JOIN persons p ON p.id=e.raw_actor AND p.enabled
         JOIN assignments a ON a.id=e.actor_stage AND a.status='active'
         JOIN assignments b ON b.id=e.bot_stage AND b.status='active'
         WHERE w.id=? AND w.generation=coalesce((SELECT generation FROM main_windows WHERE conversation=n.entry),1)
         AND json_extract(e.envelope,'$.kind')='message'
         AND NOT EXISTS(SELECT 1 FROM personal_work_moves WHERE work=n.root)
         AND NOT (d.scope='private' AND (c.platform IN('app','acp')
          OR EXISTS(SELECT 1 FROM event_reply_links WHERE event=e.id AND target IS NOT NULL)))
         AND NOT EXISTS(SELECT 1 FROM main_inputs i JOIN work_runs r ON r.execution=i.execution
          WHERE i.event=e.id AND r.work=w.work)
         AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)
         AND NOT EXISTS(SELECT 1 FROM limited_inputs WHERE event=e.id)
         AND NOT EXISTS(SELECT 1 FROM stops_waiting stop WHERE stop.entry=e.entry_id AND stop.event<e.id)
         AND NOT EXISTS(SELECT 1 FROM memory_command_events WHERE event=e.id)
         AND NOT EXISTS(SELECT 1 FROM message_readings WHERE event=e.id AND ask!='chat')
         ORDER BY e.id LIMIT 100",
    )
    .bind(wait)
    .fetch_all(&mut *conn)
    .await?;
    for (event, envelope, private, admitted) in said {
        // A command speaks to the Host, and never to the Work that waits, whichever part runs it. One accepted
        // before readings were kept is read here.
        if crate::commands::typed(conn, &serde_json::from_str(&envelope)?).await? {
            continue;
        }
        if !private && !crate::ingress::addressed::stored(conn, &envelope).await? {
            return Ok(Some((event, format!("event:{event}"))));
        }
        if admitted {
            return Ok(Some((event, format!("{}{event}", handling::DIRECT))));
        }
    }
    Ok(None)
}

async fn first_event(
    conn: &mut SqliteConnection,
    wait: &str,
    (plugin, kind): (&str, &str),
    external_source: Option<&str>,
) -> Result<Option<i64>> {
    let observed: Option<i64> = sqlx::query_scalar("SELECT e.id FROM work_waits w JOIN work_nodes n ON n.id=w.work JOIN events e ON e.entry_id=n.entry AND e.id>w.since_event JOIN accepted_sources s ON s.event_id=e.id JOIN persons p ON p.id=e.raw_actor AND p.enabled JOIN persons owner ON owner.id=n.principal AND owner.enabled JOIN assignments a ON a.id=e.actor_stage AND a.status='active' JOIN assignments b ON b.id=e.bot_stage AND b.status='active' JOIN entries d ON d.id=e.entry_id AND d.closed_at IS NULL WHERE w.id=? AND w.generation=coalesce((SELECT generation FROM main_windows WHERE conversation=n.entry),1)
     AND coalesce(p.current_root,p.id)=coalesce(owner.current_root,owner.id) AND NOT EXISTS(SELECT 1 FROM stops_waiting stop WHERE stop.entry=e.entry_id AND stop.event<e.id) AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id) AND NOT EXISTS(SELECT 1 FROM limited_inputs WHERE event=e.id) AND NOT EXISTS(SELECT 1 FROM memory_command_events WHERE event=e.id) AND NOT EXISTS(SELECT 1 FROM message_readings WHERE event=e.id AND ask!='chat')
     AND (?4 IS NULL OR json_extract(e.envelope,'$.external_source')=?4) AND EXISTS(SELECT 1 FROM host_ingress h JOIN host_installations inst ON inst.plugin=h.plugin AND inst.enabled WHERE h.event=e.id AND h.plugin=?2 AND h.accepted AND json_extract(e.envelope,'$.kind')=?3) ORDER BY e.id LIMIT 1")
        .bind(wait).bind(plugin).bind(kind).bind(external_source).fetch_optional(&mut *conn).await?;
    let notification: Option<i64> = sqlx::query_scalar(
        "SELECT p.event FROM work_waits w JOIN work_nodes n ON n.id=w.work
         LEFT JOIN persons owner ON owner.id=n.principal
         LEFT JOIN persons root ON root.id=coalesce(owner.current_root,owner.id)
         LEFT JOIN main_origins owner_origin ON owner_origin.ref=n.principal
         JOIN notification_publications p ON p.entry=n.entry AND p.event>w.since_event
         JOIN notification_target_scope grant ON grant.plugin=p.plugin AND grant.entry=p.entry AND grant.receiver=p.receiver
         JOIN host_installations i ON i.plugin=p.plugin
         JOIN host_notification_policies policy ON policy.plugin=i.plugin AND policy.revision=i.revision
         JOIN entries e ON e.id=p.entry AND e.closed_at IS NULL
         JOIN assignments receiver ON receiver.id=p.receiver AND receiver.status='active'
         LEFT JOIN persons recipient ON recipient.id=p.target_person
         WHERE w.id=?1 AND p.plugin=?2 AND p.event_type=?3 AND p.resume_waiting_work
         AND (?4 IS NULL OR json_extract(p.manifest,'$.external_source')=?4)
         AND p.state='published' AND json_extract(policy.body,'$.agent')
         AND w.generation=p.window AND p.window=coalesce((SELECT generation FROM main_windows WHERE conversation=p.entry),1)
         AND ((owner.enabled AND root.enabled AND (p.target_person IS NULL OR
             (recipient.enabled AND coalesce(recipient.current_root,recipient.id)=root.id)))
           OR (owner_origin.enabled AND owner_origin.conversation=n.entry))
         AND NOT EXISTS(SELECT 1 FROM notification_sources s JOIN invalidated_sources gone ON gone.source=s.source WHERE s.publication=p.id)
         ORDER BY p.event LIMIT 1",
    ).bind(wait).bind(plugin).bind(kind).bind(external_source).fetch_optional(conn).await?;
    Ok(observed.into_iter().chain(notification).min())
}
async fn candidate(
    conn: &mut SqliteConnection,
    id: &str,
    work: &str,
    term: &Value,
    now: i64,
) -> Result<(Option<String>, Option<i64>)> {
    let mut event = None;
    let hit = match term["kind"].as_str() {
        Some("time_due") if term["due_ms"].as_i64().is_some_and(|n| n <= now) => {
            Some(format!("time:{}", term["due_ms"]))
        }
        Some("owned_run") => {
            let key = term["target"].as_str().ok_or("lost child target")?;
            let ended: Option<String> = sqlx::query_scalar(
                "SELECT 'child:'||b.work||':'||b.status FROM work_delegation_watches t
                 JOIN work_result_boundaries b ON b.work=t.work AND b.mail>t.after_mail
                 WHERE t.wait=?3 AND t.work=?2 AND b.mail=(
                   SELECT min(m.mail) FROM work_result_boundaries m
                   WHERE m.work=t.work AND m.mail>t.after_mail)
                 UNION ALL
                 SELECT CASE WHEN w.id=?2 THEN 'child:'||w.id||':'||w.status
                             ELSE 'run:'||r.execution||':'||x.state END
                 FROM work_nodes w LEFT JOIN work_runs r ON r.work=w.id
                 LEFT JOIN executions x ON x.id=r.execution
                 WHERE w.parent=?1 AND NOT EXISTS(
                   SELECT 1 FROM work_delegation_watches WHERE wait=?3 AND work=?2)
                   AND ((w.id=?2 AND w.status IN('completed','cancelled','failed'))
                     OR (r.execution=?2 AND x.state IN('completed','held')))
                 UNION ALL
                 SELECT 'run:'||d.id||':'||d.state FROM drawings d WHERE d.id=?2 AND d.state!='running' LIMIT 1",
            )
            .bind(work)
            .bind(key)
            .bind(id)
            .fetch_optional(&mut *conn)
            .await?;
            let ended = match ended {
                Some(hit) => Some(hit),
                None => crate::host::terminal_work::outcome(conn, work, key)
                    .await?
                    .map(|status| format!("run:{key}:{status}")),
            };
            match ended {
                Some(hit) => Some(hit),
                // A delegation's request or control result that reached this Work before its
                // wait armed, still unread, wakes it as one arriving after would.
                None => sqlx::query_scalar("SELECT 'mail:'||m.source_key FROM work_mail m WHERE m.work=?1 AND m.id>coalesce((SELECT watermark FROM work_consumption WHERE work=?1),0)
                    AND CASE WHEN m.kind IN('delegation_request','control') AND json_valid(m.body) THEN json_extract(m.body,'$.work_id') END=?2 ORDER BY m.id LIMIT 1")
                    .bind(work).bind(key).fetch_optional(&mut *conn).await?,
            }
        }
        Some("question") => {
            let question = term["target"].as_str().ok_or("lost question event")?;
            let (said, own) = super::questions::answer(conn, id, question).await?.unzip();
            event = said;
            // The Work's own person instructs it; what somebody else answered keeps its own turn.
            let kind = if own == Some(true) {
                "answer:"
            } else {
                handling::ASKED
            };
            event.map(|e| format!("{kind}{e}"))
        }
        Some("conversation") => {
            let (said, hit) = first_message(conn, id).await?.unzip();
            event = said;
            hit
        }
        Some("plugin_event") => {
            let plugin = term["target"]
                .as_str()
                .zip(term["detail"].as_str())
                .ok_or("lost plugin event")?;
            event = first_event(conn, id, plugin, term["external_source"].as_str()).await?;
            event.map(|e| format!("event:{e}"))
        }
        _ => None,
    };
    Ok((hit, event))
}

/// A hit that is a delegation's question for this Work: it ends the wait whatever its mode, since
/// the run that asked cannot go on until this Work answers.
fn asks(hit: &Value) -> bool {
    hit.as_str()
        .is_some_and(|h| h.starts_with("request:") || h.starts_with("mail:request:"))
}
/// A paused Work keeps matched events, timers and completed runs in its inbox.
/// A delegation asking for action must still wait for the operator to resume it.
fn meanwhile(hit: &str, event: Option<i64>) -> bool {
    event.is_some()
        || ["time:", "child:", "run:"]
            .iter()
            .any(|kind| hit.starts_with(kind))
}
/// Whether a delegation the wait watches has a question for this Work still open, whatever hit its
/// term first: a control's result may have hit it before the question came. A question goes to the
/// Work that owns the delegation now; one that only watches it goes on waiting.
async fn asked(conn: &mut SqliteConnection, id: &str) -> Result<bool> {
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_wait_terms t JOIN work_delegations d ON d.work=t.target
        JOIN work_waits w ON w.id=t.wait
        JOIN work_nodes n ON n.id=d.work AND n.parent=w.work AND n.status IN('active','need_input','queued')
        JOIN work_delegation_requests r ON r.work=d.work AND r.turn=d.turn
        WHERE t.wait=? AND t.kind='owned_run' AND r.answer_state='open' AND r.answer_at!='native_terminal')")
        .bind(id).fetch_one(conn).await?)
}
pub async fn ready(conn: &mut SqliteConnection, id: &str, now: i64) -> Result<bool> {
    let row=sqlx::query("SELECT w.work,w.execution,w.mode,w.deadline,EXISTS(SELECT 1 FROM work_suspensions WHERE work=w.work) AS paused FROM work_waits w JOIN work_nodes n ON n.id=w.work WHERE w.id=? AND w.state='armed' AND n.goal IS NOT NULL AND n.status IN('active','need_input')").bind(id).fetch_optional(&mut *conn).await?;
    let Some(row) = row else { return Ok(false) };
    let exec: String = row.try_get("execution")?;
    let paused: bool = row.try_get("paused")?;
    if crate::runtime::effects::authorize_resume(conn, &exec)
        .await
        .is_err()
    {
        return Ok(false);
    }
    if row
        .try_get::<Option<i64>, _>("deadline")?
        .is_some_and(|n| n <= now)
    {
        return Ok(true);
    }
    if !paused && asked(conn, id).await? {
        return Ok(true);
    }
    let work: String = row.try_get("work")?;
    let conditions = terms(conn, id).await?;
    let mut hits = 0;
    for term in &conditions {
        if term["hit"].is_null() {
            let (hit, event) = candidate(conn, id, &work, term, now).await?;
            if hit.is_some_and(|hit| !paused || meanwhile(&hit, event)) {
                return Ok(true);
            }
        } else if asks(&term["hit"]) {
            return Ok(true);
        } else {
            hits += 1
        }
    }
    Ok(if row.try_get::<String, _>("mode")? == "any" {
        hits > 0
    } else {
        hits == conditions.len()
    })
}
async fn record_input(conn: &mut SqliteConnection, id: &str, work: &str, event: i64) -> Result<()> {
    let row=sqlx::query("SELECT e.envelope,w.execution FROM events e JOIN work_waits w ON w.id=? WHERE e.id=? AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)").bind(id).bind(event).fetch_one(&mut *conn).await?;
    let notification: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM notification_publications WHERE event=? AND state='published')")
        .bind(event).fetch_one(&mut *conn).await?;
    let body = if notification {
        let frame: Value = serde_json::from_str(row.try_get("envelope")?)?;
        json!({"event":event,"publisher":frame["publisher"],"event_type":frame["event_type"],
            "text":frame["summary"],"segments":frame["segments"],"payload":frame["payload"]})
        .to_string()
    } else {
        let frame: crate::ingress::admit::Frame = serde_json::from_str(row.try_get("envelope")?)?;
        json!({"event":event,"text":frame.text,"segments":frame.segments}).to_string()
    };
    let mail = mailbox::put(
        conn,
        work,
        row.try_get("execution")?,
        &format!("wait-input:{event}"),
        "matched_input",
        &body,
        None,
    )
    .await?;
    sqlx::query("INSERT OR IGNORE INTO work_wait_routed VALUES(?,?)")
        .bind(event)
        .bind(work)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT OR IGNORE INTO work_wait_mail VALUES(?,?)")
        .bind(mail)
        .bind(event)
        .execute(conn)
        .await?;
    Ok(())
}
async fn refresh(
    conn: &mut SqliteConnection,
    id: &str,
    work: &str,
    now: i64,
    paused: bool,
) -> Result<()> {
    let mut talk = None;
    for term in terms(conn, id).await? {
        if !term["hit"].is_null() {
            continue;
        }
        let (hit, event) = candidate(conn, id, work, &term, now).await?;
        if let Some(hit) = hit.filter(|hit| !paused || meanwhile(hit, event)) {
            match event {
                // Talk of a group becomes the Work's input when it ends the wait, and else is answered as any other.
                Some(event) if term["kind"] == "conversation" && !handling::only_seen(&hit) => {
                    talk = Some(event);
                }
                Some(event) if !handling::only_seen(&hit) => {
                    record_input(conn, id, work, event).await?;
                }
                _ => {}
            }
            sqlx::query("UPDATE work_wait_terms SET hit=?,event=? WHERE wait=? AND ordinal=? AND hit IS NULL").bind(hit).bind(event).bind(id).bind(term["ordinal"].as_i64()).execute(&mut *conn).await?;
        }
    }
    if let Some(event) = talk {
        let ends: bool = sqlx::query_scalar(
            "SELECT CASE w.mode WHEN 'any' THEN max(t.hit IS NOT NULL) ELSE min(t.hit IS NOT NULL) END
             FROM work_waits w JOIN work_wait_terms t ON t.wait=w.id WHERE w.id=?",
        )
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
        if ends {
            record_input(conn, id, work, event).await?;
        }
    }
    Ok(())
}
pub async fn reconcile(conn: &mut SqliteConnection, id: &str, now: i64) -> Result<bool> {
    let row=sqlx::query("SELECT w.work,w.execution,w.mode,w.deadline,EXISTS(SELECT 1 FROM work_suspensions WHERE work=w.work) AS paused FROM work_waits w JOIN work_nodes n ON n.id=w.work WHERE w.id=? AND w.state='armed' AND n.goal IS NOT NULL AND n.status IN('active','need_input')").bind(id).fetch_optional(&mut *conn).await?;
    let Some(row) = row else { return Ok(false) };
    let work: String = row.try_get("work")?;
    let exec: String = row.try_get("execution")?;
    let paused: bool = row.try_get("paused")?;
    crate::runtime::effects::authorize_resume(conn, &exec).await?;
    refresh(conn, id, &work, now, paused).await?;
    let conditions = terms(conn, id).await?;
    let hit = conditions.iter().filter(|c| !c["hit"].is_null()).count();
    let complete = if row.try_get::<String, _>("mode")? == "any" {
        hit > 0
    } else {
        hit == conditions.len() || conditions.iter().any(|c| asks(&c["hit"]))
    } || (!paused && asked(conn, id).await?);
    let expired = row
        .try_get::<Option<i64>, _>("deadline")?
        .is_some_and(|n| n <= now);
    if !complete && !expired {
        return Ok(false);
    }
    let key = format!("wait:{id}");
    let state = if complete { "woke" } else { "expired" };
    let events:Vec<i64>=sqlx::query_scalar("SELECT DISTINCT e.id FROM work_wait_terms c JOIN events e ON e.id=c.event WHERE c.wait=? AND c.hit NOT LIKE 'direct:%' AND c.hit NOT LIKE 'asked:%' AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id) ORDER BY e.id").bind(id).fetch_all(&mut *conn).await?;
    let input = json!({"wait_id":id,"outcome":state,"conditions":conditions,"events":events});
    mailbox::put(
        conn,
        &work,
        &exec,
        &key,
        "wait_signal",
        &input.to_string(),
        None,
    )
    .await?;
    if paused {
        // The signal is kept for the resume, which starts the run that reads it.
        for event in events {
            sqlx::query("INSERT OR IGNORE INTO work_sources(work,event) VALUES(?,?)")
                .bind(&work)
                .bind(event)
                .execute(&mut *conn)
                .await?;
        }
        sqlx::query("UPDATE work_waits SET state=? WHERE id=?")
            .bind(state)
            .bind(id)
            .execute(conn)
            .await?;
        return Ok(true);
    }
    let wake = tree::wake(conn, &work, &exec, &key).await?;
    for event in events {
        sqlx::query("INSERT OR IGNORE INTO main_dependencies VALUES(?,?)")
            .bind(&wake)
            .bind(event)
            .execute(&mut *conn)
            .await?;
    }
    sqlx::query("UPDATE work_waits SET state=?,wake_execution=? WHERE id=?")
        .bind(state)
        .bind(wake)
        .bind(id)
        .execute(conn)
        .await?;
    Ok(true)
}
/// A plugin may no longer tell this conversation anything: what waits there for its events, whatever else it
/// waits for, waits no more, and the Work stays open for whoever resumes it (upstream `revoke_target`).
pub(crate) async fn revoked(conn: &mut SqliteConnection, plugin: &str, entry: &str) -> Result<()> {
    sqlx::query(
        "UPDATE work_waits SET state='cancelled' WHERE state IN('proposed','armed')
          AND work IN(SELECT id FROM work_nodes WHERE entry=?2)
          AND id IN(SELECT wait FROM work_wait_terms WHERE kind='plugin_event' AND target=?1)",
    )
    .bind(plugin)
    .bind(entry)
    .execute(conn)
    .await?;
    Ok(())
}
/// The turn does not wait after all: something new for it came with the call.
pub async fn forgo(conn: &mut SqliteConnection, exec: &str, logical: &str) -> Result<()> {
    sqlx::query("UPDATE work_waits SET state='cancelled' WHERE execution=? AND logical=? AND state='proposed'")
        .bind(exec)
        .bind(logical)
        .execute(conn)
        .await?;
    Ok(())
}
pub async fn settle(conn: &mut SqliteConnection, exec: &str, logical: &str) -> Result<bool> {
    let id:Option<String>=sqlx::query_scalar("UPDATE work_waits SET state='armed' WHERE execution=? AND logical=? AND state='proposed' RETURNING id").bind(exec).bind(logical).fetch_optional(&mut *conn).await?;
    let Some(id) = id else {
        return Ok(false);
    };
    sqlx::query("UPDATE main_turns SET result=? WHERE execution=?")
        .bind(json!({"wait_id":id}).to_string())
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    if reconcile(conn, &id, clock()?).await? {
        return Ok(true);
    }
    let work: String = sqlx::query_scalar("SELECT work FROM work_waits WHERE id=?")
        .bind(&id)
        .fetch_one(&mut *conn)
        .await?;
    // Whatever came for the Work while it decided to wait is read before it waits (upstream
    // `_business_input_clause`): more results than one request takes would else lie there unread.
    let unread = super::has_mail(conn, exec, true).await?;
    if unread {
        sqlx::query("UPDATE work_waits SET state='cancelled' WHERE id=?")
            .bind(&id)
            .execute(&mut *conn)
            .await?;
        tree::wake(conn, &work, exec, &format!("unread:{id}")).await?;
        return Ok(true);
    }
    // A worker that waits holds no finish above it.
    super::delegation::release_above(conn, &work).await?;
    // A root task waiting only for the next message, or for an answer, is waiting for its user: a client can answer
    // it, and so can a reply in its conversation. A question it named takes no other answer.
    let user: Option<String> = sqlx::query_scalar(
        "SELECT min(t.kind) FROM work_wait_terms t JOIN work_nodes n ON n.id=?2 AND n.parent IS NULL
         WHERE t.wait=?1 HAVING count(*)=1 AND min(t.kind) IN('conversation','question')",
    )
    .bind(&id)
    .bind(&work)
    .fetch_optional(&mut *conn)
    .await?;
    if let Some(kind) = user {
        tree::terminal(conn, &work, exec, &id, "need_input", "").await?;
        sqlx::query("DELETE FROM work_user_questions WHERE work=?")
            .bind(&work)
            .execute(&mut *conn)
            .await?;
        if kind == "conversation" {
            super::questions::register(conn, &work, exec).await?;
        }
    }
    Ok(true)
}
pub async fn route_event(conn: &mut SqliteConnection, event: i64) -> Result<bool> {
    if sqlx::query_scalar::<_, bool>("SELECT EXISTS(SELECT 1 FROM work_wait_routed WHERE event=?)")
        .bind(event)
        .fetch_one(&mut *conn)
        .await?
    {
        return Ok(true);
    }
    let accepted: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM accepted_sources WHERE event_id=?)")
            .bind(event)
            .fetch_one(&mut *conn)
            .await?;
    if accepted && super::questions::route(conn, event, None).await? {
        return Ok(true);
    }
    deliver(conn, event).await?;
    Ok(
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM work_wait_routed WHERE event=?)")
            .bind(event)
            .fetch_one(conn)
            .await?,
    )
}
/// Show the message to the waits of its conversation. One said to Yuki is shown after its own turn has it.
pub async fn deliver(conn: &mut SqliteConnection, event: i64) -> Result<()> {
    let rows=sqlx::query("SELECT w.id,w.work,w.state,EXISTS(SELECT 1 FROM work_suspensions WHERE work=n.id) AS paused FROM work_waits w JOIN work_nodes n ON n.id=w.work JOIN events e ON e.entry_id=n.entry WHERE e.id=? AND e.id>w.since_event AND w.state IN('proposed','armed') AND n.goal IS NOT NULL").bind(event).fetch_all(&mut *conn).await?;
    for r in rows {
        let id: String = r.try_get("id")?;
        let work: String = r.try_get("work")?;
        if r.try_get::<bool, _>("paused")? {
            let now = clock()?;
            if r.try_get::<String, _>("state")? == "armed" && ready(conn, &id, now).await? {
                reconcile(conn, &id, now).await?;
            }
            continue;
        }
        refresh(conn, &id, &work, clock()?, false).await?;
        let matched: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM work_wait_terms WHERE wait=? AND event=?)",
        )
        .bind(&id)
        .bind(event)
        .fetch_one(&mut *conn)
        .await?;
        if matched && r.try_get::<String, _>("state")? == "armed" {
            reconcile(conn, &id, clock()?).await?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn paused_wait_keeps_message_answer_and_plugin_event_once_without_starting_a_run() {
        crate::commands::tests::opened("paused-events", async |db| {
            sqlx::raw_sql(
                "INSERT INTO work_runs(execution,work,occurrence,kind) VALUES('turn-1','work-1','first','root');
                 INSERT INTO main_turns(execution,conversation,window,ready_after) VALUES('turn-1','private',1,0),('turn-3','private',1,0);
                 INSERT INTO operations(namespace,operation_id,action,target,payload,state,result)
                  VALUES('turn-1','ask','external','yuki','{}','confirmed','{}');
                 INSERT INTO social_outbound(id,stage,entry,locator,namespace,child,original_actor,body,observed_at)
                  SELECT 1,'bot-stage','private','q','turn-1','ask',principal,'{\"message\":\"which?\"}',4000
                  FROM work_nodes WHERE id='work-1';
                 INSERT INTO work_waits(id,work,execution,logical,operation,mode,generation,since_event,created,state)
                  VALUES('wait','work-1','turn-1','l','o','all',1,2,4000,'armed');
                 INSERT INTO work_suspensions VALUES('work-1','operator_paused');
                 INSERT INTO work_wait_terms(wait,ordinal,kind,target,detail) VALUES
                  ('wait',0,'conversation',NULL,NULL),('wait',1,'question','4',NULL),('wait',2,'plugin_event','news','data');
                 INSERT INTO main_inputs(event,execution) VALUES(3,'turn-3');",
            )
            .execute(&mut *db)
            .await?;
            assert!(ready(db, "wait", 10).await?);
            deliver(db, 3).await?;
            assert!(!ready(db, "wait", 10).await?);
            sqlx::raw_sql(
                "INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,occurred_at,observed_at,envelope,mentions)
                  SELECT n.i,'fixture',n.i,entry_id,account_id,raw_actor,actor_stage,bot_stage,n.i*1000,n.i*1000,
                   json_set(envelope,'$.source',cast(n.i AS TEXT),'$.observed',n.i*1000,'$.occurred',n.i*1000,
                    '$.kind',n.kind,'$.segments',json(n.parts)),mentions
                  FROM events JOIN (SELECT 5 i,'message' kind,'[{\"type\":\"reply\",\"native_id\":\"q\"},{\"type\":\"text\",\"text\":\"green\"}]' parts
                    UNION ALL SELECT 6,'data','[]') n WHERE events.id=3;
                 INSERT INTO accepted_sources VALUES(5),(6);
                 INSERT INTO host_installations(plugin,namespace,revision,grants,tools,enabled)
                  VALUES('news','news','1','[]','[]',0);
                 INSERT INTO host_ingress(plugin,source,event,accepted) VALUES('news','6',6,1);",
            )
            .execute(&mut *db)
            .await?;
            deliver(db, 5).await?;
            assert!(!ready(db, "wait", 10).await?);
            sqlx::query("UPDATE host_installations SET enabled=1 WHERE plugin='news'")
                .execute(&mut *db)
                .await?;
            deliver(db, 6).await?;
            deliver(db, 6).await?;
            let hits: Vec<String> =
                sqlx::query_scalar("SELECT hit FROM work_wait_terms WHERE wait='wait' ORDER BY ordinal")
                    .fetch_all(&mut *db)
                    .await?;
            assert_eq!(hits, ["direct:3", "answer:5", "event:6"]);
            let held: bool = sqlx::query_scalar(
                "SELECT state='woke' AND wake_execution IS NULL
                  AND EXISTS(SELECT 1 FROM work_suspensions WHERE work='work-1')
                  AND (SELECT count(*) FROM work_mail WHERE work='work-1' AND kind='wait_signal')=1
                  AND (SELECT count(*) FROM work_runs WHERE work='work-1')=1
                 FROM work_waits WHERE id='wait'",
            )
            .fetch_one(db)
            .await?;
            assert!(held);
            Ok(())
        })
        .await;
    }

    #[tokio::test]
    async fn waiting_work_sees_the_next_message_once_its_turn_has_it_and_never_a_command() {
        crate::commands::tests::opened("wait-command", async |db| {
            sqlx::query(
                "INSERT INTO work_waits(id,work,execution,logical,operation,mode,generation,since_event,created,state)
                 VALUES('wait','work-1','turn-1','l','o','any',1,1,1,'armed')",
            )
            .execute(&mut *db)
            .await?;
            // Message 2 is `/ai admin session stop`, which another part answers.
            assert_eq!(first_message(db, "wait").await?, None);
            // The turn of message 3 has it now, and the Work that waits sees that.
            sqlx::raw_sql("INSERT INTO main_inputs(event,execution) VALUES(2,'turn-2'),(3,'turn-3')")
                .execute(&mut *db)
                .await?;
            assert_eq!(
                first_message(db, "wait").await?,
                Some((3, "direct:3".into()))
            );
            // Talk of a group behind a stop that has not been carried out is left to it.
            sqlx::raw_sql(
                "INSERT INTO work_nodes(id,root,owner_execution,principal,entry,budget,profile,goal,status,updated)
                  SELECT 'here','here','turn-1',principal,'group','here','{}','fixture','active',1
                  FROM work_nodes WHERE id='work-1';
                 INSERT INTO work_waits(id,work,execution,logical,operation,mode,generation,since_event,created,state)
                  VALUES('talk','here','turn-1','l','p','any',1,1,1,'armed');
                 INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,
                   occurred_at,observed_at,envelope,mentions)
                  SELECT n.id,'fixture',n.id,'group',account_id,raw_actor,actor_stage,bot_stage,occurred_at,observed_at,
                   json_set(envelope,'$.space','[\"qq\",\"qq\",\"700\"]','$.segments[0].text',n.words),'[]'
                  FROM events JOIN (SELECT 8 AS id,'/ai stop' AS words UNION SELECT 9,'open talk') n WHERE events.id=1;
                 INSERT INTO accepted_sources VALUES(8),(9);
                 INSERT INTO chat_commands(event,execution,state,stop) VALUES(8,'turn-1','pending','asked');
                 INSERT INTO memory_command_events(event,execution) VALUES(8,'turn-1');",
            )
            .execute(&mut *db)
            .await?;
            assert_eq!(first_message(db, "talk").await?, None);
            sqlx::query("UPDATE chat_commands SET state='done',stop='done'")
                .execute(&mut *db)
                .await?;
            assert_eq!(
                first_message(db, "talk").await?,
                Some((9, "event:9".into()))
            );
            Ok(())
        })
        .await;
    }
}
