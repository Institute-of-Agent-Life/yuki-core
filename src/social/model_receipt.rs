//! What the model reads of its own sends, from their parts and the events they became.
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

/// One planned message of a send, as it stands.
struct Part {
    operation: String,
    state: String,
    error: Option<String>,
    kinds: Option<String>,
    event: Option<i64>,
}

type Stored = (String, String, Option<String>, Option<String>, Option<i64>);
impl From<Stored> for Part {
    fn from((operation, state, error, kinds, event): Stored) -> Self {
        Self {
            operation,
            state,
            error,
            kinds,
            event,
        }
    }
}

/// The messages of a send QQ was given, in their order.
const PLANNED: &str = "SELECT s.child AS operation,s.state,s.error,
    CASE WHEN s.wire_action LIKE 'upload_%' THEN 'file' ELSE
     (SELECT group_concat(json_extract(m.value,'$.type')) FROM json_each(s.params,'$.message') m) END AS kinds,d.event
   FROM social_parts s LEFT JOIN social_outbound a ON a.namespace=s.namespace AND a.child=s.child
   LEFT JOIN personal_deliveries d ON d.outbound=a.id
   WHERE s.namespace=? AND s.operation_id=? ORDER BY s.ordinal";

/// Those of a send another platform's plugin was given.
const ROUTED: &str = "SELECT o.operation_id AS operation,o.state,json_extract(o.result,'$.error') AS error,
    concat_ws(',',CASE WHEN json_type(h.args,'$.media')='object' THEN
      CASE WHEN json_extract(p.payload,'$.as_file')=1 OR json_extract(p.payload,'$.attachment_kind')='file' THEN 'file'
       ELSE coalesce((SELECT v.kind FROM media_versions v WHERE v.id=json_extract(h.args,'$.media.artifact_id')),'file') END END,
     CASE WHEN json_type(h.args,'$.part.text_range') IS NOT NULL OR coalesce(json_extract(h.args,'$.part.text'),'')<>'' THEN 'text' END) AS kinds,
    d.event
   FROM operations o JOIN operations p ON p.namespace=o.namespace AND p.operation_id=o.parent
   JOIN host_calls h ON h.execution=o.namespace AND h.operation=o.operation_id AND h.method='gateway.dispatch_part'
   LEFT JOIN social_outbound a ON a.namespace=o.namespace AND a.child=o.operation_id
   LEFT JOIN personal_deliveries d ON d.outbound=a.id
   WHERE o.namespace=? AND o.parent=? ORDER BY o.ordinal";

impl Part {
    fn status(&self) -> &str {
        match self.state.as_str() {
            "confirmed" => "succeeded",
            "prepared" | "intent" => "not_sent",
            "failed" => "failed",
            _ => "unknown",
        }
    }
    /// What it carried: its picture or file, then its words.
    fn kind(&self) -> Option<String> {
        let carried: Vec<&str> = self.kinds.as_deref()?.split(',').collect();
        let media = ["image", "file"]
            .into_iter()
            .find(|kind| carried.contains(kind));
        let words = carried
            .iter()
            .any(|kind| matches!(*kind, "text" | "at"))
            .then_some("text");
        let kinds: Vec<&str> = media.into_iter().chain(words).collect();
        (!kinds.is_empty()).then(|| kinds.join("+"))
    }
}

/// What the model reads of a send that ended: its outcome and each planned message's, never the words again
/// (upstream agent_adapter.py `receipt_view`, repository.py `part_views`). None for one refused before anything left.
pub(crate) async fn view(db: &mut SqliteConnection, exec: &str, op: &str) -> Result<Option<Value>> {
    let ended: Option<Option<String>> = sqlx::query_scalar(
        "SELECT result FROM operations WHERE namespace=? AND operation_id=? AND action='external' AND target IN('send','recall_message')
         AND state IN('confirmed','failed','unknown')",
    )
    .bind(exec)
    .bind(op)
    .fetch_optional(&mut *db)
    .await?;
    let Some(Some(result)) = ended else {
        return Ok(None);
    };
    let result: Value = serde_json::from_str(&result)?;
    if result["action"] == "recall_own_message" {
        return Ok(Some(recalled(op, &result)));
    }
    let mut stored: Vec<Stored> = sqlx::query_as(PLANNED)
        .bind(exec)
        .bind(op)
        .fetch_all(&mut *db)
        .await?;
    if stored.is_empty() {
        stored = sqlx::query_as(ROUTED)
            .bind(exec)
            .bind(op)
            .fetch_all(&mut *db)
            .await?;
    }
    let parts: Vec<Part> = stored.into_iter().map(Part::from).collect();
    let has = |status: &str| parts.iter().any(|part| part.status() == status);
    let status = if !parts.is_empty() {
        if parts.iter().all(|part| part.status() == "not_sent") {
            return Ok(None);
        }
        if has("unknown") || has("not_sent") {
            "unknown"
        } else if has("failed") {
            "failed"
        } else {
            "succeeded"
        }
    } else if result["status"] == "sent" {
        // The App has it as soon as it is written down.
        "succeeded"
    } else {
        // A sticker alone: nothing is said until it is its own message.
        match result["sticker"]["status"].as_str() {
            Some("accepted" | "succeeded") => "accepted",
            Some("unknown") => "unknown",
            Some(_) => "failed",
            None => return Ok(None),
        }
    };
    let mut out = json!({"status":status,"operation_id":op});
    if parts.len() > 1 {
        out["parts"] = parts
            .iter()
            .enumerate()
            .map(|(index, part)| {
                let status = part.status();
                let mut shown = json!({"index":index,"status":status});
                if let Some(kind) = part.kind() {
                    shown["kind"] = json!(kind);
                }
                // One that never left has nothing to look up.
                if status != "not_sent" {
                    shown["operation_id"] = json!(part.operation);
                }
                if let Some(event) = part.event {
                    shown["event_id"] = json!(event);
                }
                if let Some(error) = &part.error {
                    shown["error"] = json!(error);
                }
                shown
            })
            .collect();
    } else if let Some(event) = parts
        .first()
        .and_then(|part| part.event)
        .or_else(|| result["event_id"].as_i64())
    {
        out["event_id"] = json!(event);
    }
    let artifact: Option<String> = sqlx::query_scalar(
        "SELECT v.version FROM social_part_versions v WHERE v.namespace=?1 AND (v.child=?2
          OR v.child IN(SELECT child FROM social_parts WHERE namespace=?1 AND operation_id=?2)
          OR v.child IN(SELECT operation_id FROM operations WHERE namespace=?1 AND parent=?2 AND target<>'selected_image')) LIMIT 1",
    )
    .bind(exec)
    .bind(op)
    .fetch_optional(&mut *db)
    .await?;
    if let Some(artifact) = artifact {
        out["artifact_id"] = json!(artifact);
    }
    for field in ["sticker", "mentioned_accounts", "unresolved_mentions"] {
        if !result[field].is_null() {
            out[field] = result[field].clone();
        }
    }
    if matches!(status, "failed" | "unknown") {
        let sent = has("succeeded");
        let unknown = status == "unknown";
        out["ok"] = json!(false);
        out["error"] = json!(result["error"].as_str().unwrap_or(if unknown {
            "delivery_uncertain"
        } else {
            "delivery_failed"
        }));
        out["message"] = json!(if sent || unknown {
            "parts 按原顺序列出各段内容类型与状态。succeeded 与 unknown 的段不要重发，unknown 可用 read_chat(target={operation_id}) 查该段回执；只可另发 not_sent 的段，需要交代时说明哪段未确认。"
        } else {
            "发送前或发送时明确失败，没有消息送达"
        });
    }
    Ok(Some(out))
}

/// What the model reads of a message it took back.
fn recalled(op: &str, result: &Value) -> Value {
    let (status, error, message) = match result["status"].as_str() {
        Some("succeeded") => return json!({"status":"succeeded","operation_id":op}),
        Some("failed") => (
            "failed",
            "delivery_failed",
            "发送前或发送时明确失败，没有消息送达",
        ),
        _ => (
            "unknown",
            "delivery_uncertain",
            "结果未知，不要重试。用 read_chat 查原 operation_id",
        ),
    };
    json!({"ok":false,"error":error,"message":message,"status":status,"operation_id":op})
}

/// Ties the turn to the messages it sent, while they can still be read: one taken back or erased since ends the turn
/// before its next request (`stale`). One with a picture or a quote is not tied.
pub(crate) async fn depend(db: &mut SqliteConnection, exec: &str, op: &str) -> Result<()> {
    let sent: Vec<(String, String, String, i64, i64)> = sqlx::query_as(
        "SELECT p.actor,p.entry,p.stage,l.event,
          (SELECT count(*) FROM social_parts n WHERE n.namespace=p.namespace AND n.operation_id=p.operation_id)
         FROM social_plans p JOIN operations o ON o.namespace=p.namespace AND o.operation_id=p.operation_id
         JOIN social_parts s ON s.namespace=p.namespace AND s.operation_id=p.operation_id
         JOIN personal_live_deliveries l ON l.namespace=s.namespace AND l.child=s.child AND l.entry=p.entry AND l.stage=p.stage
         JOIN history_public_events h ON h.event=l.event AND h.outbound=l.id AND h.entry=l.entry
         JOIN entries e ON e.id=l.entry AND e.closed_at IS NULL
         JOIN assignments b ON b.id=l.stage AND b.status='active'
         LEFT JOIN main_windows w ON w.conversation=l.entry
         WHERE p.namespace=? AND p.operation_id=? AND o.action='external' AND o.target='send' AND o.state='confirmed'
          AND s.state='confirmed' AND coalesce(w.generation,1)=p.window
          AND NOT EXISTS(SELECT 1 FROM json_each(s.params,'$.message') m WHERE json_extract(m.value,'$.type') NOT IN('text','at','file')
           OR json_extract(m.value,'$.type')='at' AND json_type(m.value,'$.mention') IS NULL)
          AND (NOT (s.wire_action LIKE 'upload_%' OR coalesce(json_extract(s.params,'$.message[0].type'),'')='file')
           OR EXISTS(SELECT 1 FROM personal_artifact_events v JOIN media_version_readers r ON r.version=v.id
            WHERE v.event=l.event AND v.namespace=l.namespace AND r.reader=p.namespace))",
    )
    .bind(exec)
    .bind(op)
    .fetch_all(&mut *db)
    .await?;
    let Some((actor, entry, stage, _, planned)) = sent.first() else {
        return Ok(());
    };
    if usize::try_from(*planned)? != sent.len()
        || !receipt_scope(db, exec, actor).await?.permits(entry, stage)
    {
        return Ok(());
    }
    for (_, _, _, event, _) in &sent {
        sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
            .bind(exec)
            .bind(event)
            .execute(&mut *db)
            .await?;
    }
    Ok(())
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
