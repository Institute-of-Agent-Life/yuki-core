//! Read the model's text-send result from the same acknowledged child and event.
//! Transport locators and planned text cannot substitute for that event.
use crate::Result;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub(crate) const CHANGED: &str = "send_receipt_source_changed";
#[derive(Debug)]
pub(crate) struct SourceChanged;
impl std::fmt::Display for SourceChanged {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(CHANGED)
    }
}
impl std::error::Error for SourceChanged {}

/// What a turn reads of its own sends: where a person's turn or one of hers may write is settled when it
/// sends, so its receipts are its own. A notice's turn has an origin, not a human history principal: its
/// receipts are limited to its publication, or another entry of the person it was published to.
/// This does not grant the plugin access to the recipient's conversation history.
enum ReceiptScope {
    Publication {
        entry: String,
        receiver: String,
        others: Vec<String>,
    },
    Own,
}

impl ReceiptScope {
    fn permits(&self, entry: &str, stage: &str) -> bool {
        match self {
            Self::Publication {
                entry: target,
                receiver,
                others,
            } => target == entry && receiver == stage || others.iter().any(|other| other == entry),
            Self::Own => true,
        }
    }
}

async fn receipt_scope(db: &mut SqliteConnection, exec: &str, actor: &str) -> Result<ReceiptScope> {
    crate::runtime::effects::authorize(db, exec, actor, false).await?;
    let Some((_, entry, receiver)) = crate::host::notification::binding(db, exec).await? else {
        return Ok(ReceiptScope::Own);
    };
    let others = sqlx::query_scalar(
        "SELECT d.id FROM entries home JOIN assignments a ON a.id=home.actor_stage JOIN persons p ON p.id=a.original_person
         JOIN persons q ON coalesce(q.current_root,q.id)=coalesce(p.current_root,p.id) JOIN assignments b ON b.original_person=q.id
         JOIN entries d ON d.actor_stage=b.id AND d.scope='private' WHERE home.id=? AND home.scope='private' AND d.id!=home.id",
    )
    .bind(&entry)
    .fetch_all(db)
    .await?;
    Ok(ReceiptScope::Publication {
        entry,
        receiver,
        others,
    })
}

/// Adds what the send's own receipt said of its picture and of whom it mentions. The picture's later
/// outcome is its own receipt's; one the model has already read never changes.
async fn own_words(
    db: &mut SqliteConnection,
    exec: &str,
    op: &str,
    data: &mut Value,
) -> Result<()> {
    let said: Option<Option<String>> =
        sqlx::query_scalar("SELECT result FROM operations WHERE namespace=? AND operation_id=?")
            .bind(exec)
            .bind(op)
            .fetch_optional(db)
            .await?;
    let Some(said) = said.flatten() else {
        return Ok(());
    };
    let said: Value = serde_json::from_str(&said)?;
    for field in ["sticker", "mentioned_accounts", "unresolved_mentions"] {
        if !said[field].is_null() {
            data[field] = said[field].clone();
        }
    }
    Ok(())
}

/// The words of a message that is nothing but text and mentions, each mention as it was written.
fn words(body: &Value) -> Option<String> {
    let segments = body["message"].as_array().filter(|all| !all.is_empty())?;
    segments
        .iter()
        .map(|segment| match segment["type"].as_str() {
            Some("text") => segment["data"]["text"].as_str(),
            Some("at") => segment["mention"]["text"].as_str(),
            _ => None,
        })
        .collect()
}

pub(crate) async fn confirmed_text(
    db: &mut SqliteConnection,
    exec: &str,
    op: &str,
) -> Result<Option<String>> {
    let Some(r)=sqlx::query(
        "SELECT p.actor,p.entry,p.stage,p.scope,p.window,anchor.event,
                CASE p.scope WHEN 'private' THEN (SELECT coalesce(who.current_root,who.id) FROM persons who WHERE who.id=dst.original_person) ELSE space.id END AS subject
         FROM social_plans p JOIN operations o ON o.namespace=p.namespace AND o.operation_id=p.operation_id
         JOIN social_parts s ON s.namespace=p.namespace AND s.operation_id=p.operation_id AND s.ordinal=0
         JOIN social_outbound ack ON ack.namespace=s.namespace AND ack.child=s.child AND ack.entry=p.entry AND ack.stage=p.stage
         JOIN personal_deliveries anchor ON anchor.outbound=ack.id
         JOIN entries e ON e.id=p.entry LEFT JOIN contact_spaces space ON space.space_key=e.space
         LEFT JOIN assignments dst ON dst.id=p.recipient_stage
         WHERE p.namespace=? AND p.operation_id=? AND o.action='external' AND o.target='send' AND o.state='confirmed'
         AND s.state='confirmed' AND s.wire_action IN('send_private_msg','send_group_msg')
         AND json_array_length(s.params,'$.message')>0 AND NOT EXISTS(SELECT 1 FROM json_each(s.params,'$.message') m
          WHERE json_extract(m.value,'$.type')<>'text' AND (json_extract(m.value,'$.type')<>'at' OR json_type(m.value,'$.mention') IS NULL))
         AND NOT EXISTS(SELECT 1 FROM social_parts n WHERE n.namespace=p.namespace AND n.operation_id=p.operation_id AND n.ordinal>0)"
    ).bind(exec).bind(op).fetch_optional(&mut *db).await? else {return Ok(None)};
    let Some(subject) = r.try_get::<Option<String>, _>("subject")? else {
        return Ok(None);
    };
    let actor: &str = r.try_get("actor")?;
    let entry: &str = r.try_get("entry")?;
    let event: i64 = r.try_get("event")?;
    let stage: &str = r.try_get("stage")?;
    let scope = receipt_scope(db, exec, actor).await?;
    let live: Option<String> = if scope.permits(entry, stage) {
        sqlx::query_scalar(
            "SELECT l.body FROM personal_live_deliveries l
             JOIN history_public_events h ON h.event=l.event AND h.outbound=l.id AND h.entry=l.entry
             JOIN social_parts s ON s.child=l.child AND s.namespace=l.namespace
             JOIN entries e ON e.id=l.entry AND e.closed_at IS NULL
             JOIN assignments b ON b.id=l.stage AND b.status='active'
             LEFT JOIN main_windows w ON w.conversation=l.entry
             WHERE l.namespace=? AND s.operation_id=? AND l.event=? AND l.entry=? AND l.stage=?
             AND coalesce(w.generation,1)=?",
        )
        .bind(exec)
        .bind(op)
        .bind(event)
        .bind(entry)
        .bind(stage)
        .bind(r.try_get::<i64, _>("window")?)
        .fetch_optional(&mut *db)
        .await?
    } else {
        None
    };
    let live = live
        .map(|body| serde_json::from_str::<Value>(&body))
        .transpose()?
        .and_then(|body| words(&body));
    let mut data = json!({"operation_id":op,"action":"send_message","status":"succeeded",
      "target":{"kind":if r.try_get::<&str,_>("scope")?=="private" {"person"} else {"space"},"id":subject},
      "presence_id":stage,"event_id":live.as_ref().map(|_|event),"original_event_id":event,
      "original_conversation_id":entry,"error_category":Value::Null,"text_planned":true,"delivered_text_available":live.is_some()});
    if let Some(text) = live {
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
            .bind(exec)
            .bind(event)
            .execute(&mut *db)
            .await?;
        data["delivered_text"] = json!(text);
    }
    own_words(db, exec, op, &mut data).await?;
    Ok(Some(json!({"ok":true,"data":data,"retryable":false,"mutation_committed":true,"provider_id":"core","tool_name":"send"}).to_string()))
}

/// Reconstruct a completed text batch, or a file with any number of caption lines, none included,
/// from every visible acknowledgement.
pub(crate) async fn confirmed_parts(
    db: &mut SqliteConnection,
    exec: &str,
    op: &str,
) -> Result<Option<String>> {
    let rows=sqlx::query(
        "SELECT p.actor,p.entry,p.stage,p.scope,p.window,s.ordinal,s.child,s.wire_action,
         CASE p.scope WHEN 'private' THEN (SELECT coalesce(who.current_root,who.id) FROM persons who WHERE who.id=dst.original_person) ELSE space.id END AS subject,
         d.event,d.body,v.id AS artifact,v.filename,v.digest,v.size,v.kind,
         (SELECT count(*) FROM social_parts all_parts WHERE all_parts.namespace=p.namespace AND all_parts.operation_id=p.operation_id) AS planned
         FROM social_plans p
         JOIN operations o ON o.namespace=p.namespace AND o.operation_id=p.operation_id
         JOIN social_parts s ON s.namespace=p.namespace AND s.operation_id=p.operation_id
         JOIN personal_live_deliveries d ON d.namespace=s.namespace AND d.child=s.child AND d.entry=p.entry AND d.stage=p.stage
         JOIN history_public_events h ON h.event=d.event AND h.outbound=d.id AND h.entry=p.entry
         JOIN entries e ON e.id=p.entry AND e.closed_at IS NULL
         JOIN assignments bot ON bot.id=p.stage AND bot.status='active'
         LEFT JOIN main_windows w ON w.conversation=e.id
         LEFT JOIN assignments dst ON dst.id=p.recipient_stage
         LEFT JOIN contact_spaces space ON space.space_key=e.space
         LEFT JOIN personal_artifact_events v ON v.event=d.event AND v.namespace=d.namespace
              AND EXISTS(SELECT 1 FROM media_version_readers r WHERE r.version=v.id AND r.reader=p.namespace)
         WHERE p.namespace=? AND p.operation_id=? AND o.action='external' AND o.target='send'
           AND o.state='confirmed' AND s.state='confirmed' AND coalesce(w.generation,1)=p.window
         ORDER BY s.ordinal"
    ).bind(exec).bind(op).fetch_all(&mut *db).await?;
    let Some(first) = rows.first() else {
        return Ok(None);
    };
    if first.try_get::<i64, _>("planned")? != rows.len() as i64 {
        return Ok(None);
    }
    let entry: &str = first.try_get("entry")?;
    let scope = receipt_scope(db, exec, first.try_get("actor")?).await?;
    let Some(subject) = first.try_get::<Option<&str>, _>("subject")? else {
        return Ok(None);
    };
    if !scope.permits(entry, first.try_get("stage")?) {
        return Ok(None);
    }
    let target = json!({"kind":if first.try_get::<&str,_>("scope")?=="private"{"person"}else{"space"},"id":subject});
    let mut parts = Vec::with_capacity(rows.len());
    let mut events = Vec::with_capacity(rows.len());
    let mut sent_file = false;
    let mut data = json!({"operation_id":op,"status":"succeeded","target":target,
        "event_id":null,"original_event_id":null,"original_conversation_id":null,"error_category":null,
        "planned_messages":rows.len(),"sent_messages":rows.len()});
    for (index, row) in rows.iter().enumerate() {
        if row.try_get::<i64, _>("ordinal")? != index as i64 {
            return Ok(None);
        }
        let event: i64 = row.try_get("event")?;
        let mut child = json!({"operation_id":row.try_get::<&str,_>("child")?,"action":"send_message",
            "status":"succeeded","target":target,"presence_id":row.try_get::<&str,_>("stage")?,
            "event_id":event,"original_event_id":event,"original_conversation_id":entry,"error_category":null,
            "delivered_text_available":true});
        let wire: &str = row.try_get("wire_action")?;
        let uploaded = matches!(wire, "upload_private_file" | "upload_group_file");
        let body: Option<Value> = match wire {
            "send_private_msg" | "send_group_msg" | "upload_private_file" | "upload_group_file" => {
                Some(serde_json::from_str(row.try_get("body")?)?)
            }
            _ => None,
        };
        // The file comes first, then any number of confirmed caption lines.
        let bound = index == 0 && row.try_get::<Option<&str>, _>("artifact")?.is_some();
        let named = |fields: &Value| {
            fields["file"].as_str().is_some_and(|s| !s.is_empty())
                && fields["name"].as_str().is_some_and(|s| !s.is_empty())
        };
        // v4.0 uploaded a file with its reference and name as parameters; a private file is now one
        // send_private_msg file segment carrying the same two fields.
        let file = match body.as_ref() {
            Some(body) if uploaded => named(body),
            Some(body) => body["message"].as_array().is_some_and(|message| {
                matches!(message.as_slice(), [one] if one["type"] == "file" && named(&one["data"]))
            }),
            None => false,
        };
        match body {
            _ if bound && file => {
                for (key, column) in [
                    ("artifact_id", "artifact"),
                    ("name", "filename"),
                    ("filename", "filename"),
                    ("version", "digest"),
                ] {
                    let value = json!(row.try_get::<&str, _>(column)?);
                    data[key] = value.clone();
                    child[key] = value;
                }
                data["attachment_kind"] = json!("file");
                child["attachment_kind"] = json!("file");
                data["size"] = json!(row.try_get::<i64, _>("size")?);
                child["size"] = data["size"].clone();
                child["text_planned"] = json!(false);
                child["delivered_text"] = json!("");
                sent_file = true;
            }
            Some(body) if !uploaded => {
                let Some(text) = words(&body) else {
                    return Ok(None);
                };
                child["text_planned"] = json!(true);
                child["delivered_text"] = json!(text);
            }
            _ => return Ok(None),
        }
        parts.push(child);
        events.push(event);
    }
    // One text message alone is confirmed_text's.
    if parts.len() == 1 && !sent_file {
        return Ok(None);
    }
    for event in events {
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
            .bind(exec)
            .bind(event)
            .execute(&mut *db)
            .await?;
    }
    data["parts"] = json!(parts);
    own_words(db, exec, op, &mut data).await?;
    Ok(Some(
        json!({"ok":true,"data":data,"retryable":false,"mutation_committed":true,
        "provider_id":"core","tool_name":"send"})
        .to_string(),
    ))
}

/// Previously sent provider bodies are immutable: once any included delivery loses
/// its read proof, stop this execution instead of sending copied text or a derived reply.
pub(crate) async fn stale(db: &mut SqliteConnection, exec: &str, actor: &str) -> Result<bool> {
    let rows=sqlx::query("SELECT a.entry,a.stage,
        EXISTS(SELECT 1 FROM personal_live_deliveries l
            JOIN history_public_events h ON h.event=l.event AND h.outbound=l.id AND h.entry=l.entry
            JOIN entries e ON e.id=l.entry AND e.closed_at IS NULL
            JOIN assignments b ON b.id=l.stage AND b.status='active'
            LEFT JOIN main_windows w ON w.conversation=l.entry
            WHERE l.id=a.id AND l.event=d.event
            -- A new session elsewhere is no matter of this turn's own conversation.
            AND (coalesce(w.generation,1)=p.window
                OR NOT EXISTS(SELECT 1 FROM main_turns t WHERE t.execution=d.execution AND t.conversation=l.entry))
            AND (NOT (s.wire_action IN ('upload_private_file','upload_group_file') OR coalesce(json_extract(s.params,'$.message[0].type'),'')='file') OR EXISTS(
                SELECT 1 FROM personal_artifact_events v JOIN media_version_readers reader ON reader.version=v.id
                WHERE v.event=l.event AND v.namespace=l.namespace AND reader.reader=d.execution))) AS visible
        FROM main_dependencies d JOIN personal_deliveries key ON key.event=d.event
        JOIN social_outbound a ON a.id=key.outbound JOIN social_parts s ON s.namespace=a.namespace AND s.child=a.child
        JOIN social_plans p ON p.namespace=s.namespace AND p.operation_id=s.operation_id
        WHERE d.execution=? AND (a.namespace=d.execution OR EXISTS(
            SELECT 1 FROM work_runs r JOIN work_runs sender ON sender.work=r.work
            JOIN work_mail m ON m.work=r.work AND m.kind='human_answer'
            JOIN work_wait_mail link ON link.mail=m.id AND link.source_event=d.event
            WHERE r.execution=d.execution AND sender.execution=a.namespace))").bind(exec).fetch_all(&mut *db).await?;
    if rows.is_empty() {
        return Ok(false);
    }
    let scope = receipt_scope(db, exec, actor).await?;
    for row in rows {
        if !row.try_get::<bool, _>("visible")?
            || !scope.permits(row.try_get("entry")?, row.try_get("stage")?)
        {
            return Ok(true);
        }
    }
    Ok(false)
}
