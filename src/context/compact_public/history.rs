use super::{checkpoint, hash};
use crate::{
    Result,
    context::event::{self, local},
    runtime::effects,
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::HashMap;

/// How long one sender's messages stay under one header (upstream `event_prompt.py`,
/// `_MAIN_HISTORY_GROUP_SPAN`).
const SPAN: i64 = 5 * 60 * 1000;

#[derive(Clone)]
pub(super) struct Fragment {
    pub item: i64,
    pub revision: i64,
    pub key: String,
    pub digest: String,
    pub message: Value,
    pub event: Option<i64>,
    pub producer: Option<String>,
    /// When it was said.
    at: Option<i64>,
}
impl Fragment {
    /// Whose header it stands under, without the clock: messages of one such sender may share it.
    fn sender(&self) -> Option<String> {
        let (header, _) = self.message["content"].as_str()?.split_once('\n')?;
        let (_, who) = header.split_once('｜')?;
        Some(json!([self.message["role"], who, self.producer]).to_string())
    }
}
/// A message of Yuki's own, as upstream shows her one: under her current name and the account that
/// sent it, or, where nobody had spoken to her, under what made her write. What a message of another
/// conversation made her say here names that message.
fn own_line(
    row: &sqlx::sqlite::SqliteRow,
    zone: &str,
    name: &str,
    text: &str,
) -> Result<Option<String>> {
    let Some(event) = row.try_get::<Option<i64>, _>("delivered")? else {
        return Ok(None);
    };
    let Some(sent) = row.try_get::<Option<i64>, _>("sent_at")? else {
        return Ok(None);
    };
    let clock = local(sent, zone)?.format("%H:%M:%S");
    let origin: Option<&str> = row.try_get("origin")?;
    let kind: Option<&str> = row.try_get("origin_kind")?;
    let notice = kind == Some("plugin");
    let alone = origin.is_some_and(|o| o.starts_with("proactive:"));
    let who = match row.try_get::<Option<i64>, _>("notice")? {
        Some(cause) if notice => format!("主动消息｜由外部事件 #{cause} 触发"),
        None if notice => "主动消息｜历史来源未知".to_owned(),
        _ if alone => "主动消息｜Yuki 主动发起".to_owned(),
        _ => format!("{}|presence:{}", name, row.try_get::<&str, _>("stage")?),
    };
    let relay = match row.try_get::<Option<i64>, _>("cause")? {
        Some(cause) => format!("|转达:#{cause}"),
        None => String::new(),
    };
    Ok(Some(format!("[{clock}｜{who}]\n#{event}{relay}>{text}")))
}
pub(super) async fn current(
    conn: &mut SqliteConnection,
    item: i64,
    zone: &str,
) -> Result<Option<Fragment>> {
    let row=sqlx::query("SELECT h.id,h.revision,h.source_event,h.outbound,e.envelope,e.occurred_at,o.body,o.namespace,o.child,o.stage,o.observed_at AS sent_at,d.event AS delivered,m.ref AS origin,m.kind AS origin_kind,
      (SELECT p.event FROM notification_publications p WHERE p.origin=m.ref AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=p.event)) AS notice,
      (WITH RECURSIVE up(id) AS(SELECT o.namespace UNION SELECT g.parent FROM up JOIN executions u ON u.id=up.id JOIN main_origins g ON g.ref=u.origin AND g.kind IN('work','child') WHERE g.parent IS NOT NULL)
       SELECT s.id FROM up JOIN executions u ON u.id=up.id JOIN events s ON s.id=u.source WHERE s.entry_id!=o.entry AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=s.id) LIMIT 1) AS cause
      FROM history_items h LEFT JOIN events e ON e.id=h.source_event LEFT JOIN social_outbound o ON o.id=h.outbound
      LEFT JOIN personal_deliveries d ON d.outbound=o.id LEFT JOIN executions x ON x.id=o.namespace LEFT JOIN main_origins m ON m.ref=x.origin
      WHERE h.id=? AND h.visible AND ((h.source_event IS NOT NULL AND json_extract(e.envelope,'$.kind')='message' AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)) OR (h.outbound IS NOT NULL AND o.body!='{}' AND NOT o.recalled AND NOT EXISTS(SELECT 1 FROM kept_after_forget k WHERE k.outbound=o.id AND NOT k.shown)))")
        .bind(item).fetch_optional(&mut *conn).await?;
    let Some(row) = row else { return Ok(None) };
    let event: Option<i64> = row.try_get("source_event")?;
    let producer: Option<String> = row.try_get("namespace")?;
    let mut at: Option<i64> = if event.is_some() {
        row.try_get("occurred_at")?
    } else {
        row.try_get("sent_at")?
    };
    let (key, source, message) = if let Some(event) = event {
        let raw: String = row.try_get("envelope")?;
        let source: Value = serde_json::from_str(&raw)?;
        (
            format!("event:{event}"),
            source,
            json!({"role":"user","content":crate::context::event::line(conn,event,zone).await?}),
        )
    } else {
        let raw: Value = serde_json::from_str(row.try_get("body")?)?;
        let mut text = crate::history::outbound_text(row.try_get("body")?)?;
        if !text.is_empty() {
            let name = event::current_name(conn).await?;
            match own_line(&row, zone, &name, &text)? {
                Some(line) => text = line,
                // Without a header it can share none.
                None => at = None,
            }
        }
        (
            json!(["outbound", producer, row.try_get::<String, _>("child")?]).to_string(),
            match row.try_get::<Option<i64>, _>("cause")? {
                Some(cause) => json!([raw, cause]),
                None => raw,
            },
            json!({"role":"assistant","content":text}),
        )
    };
    if message["content"].as_str().is_none_or(str::is_empty) {
        return Ok(None);
    }
    Ok(Some(Fragment {
        item,
        revision: row.try_get("revision")?,
        key,
        digest: hash(&source),
        message,
        event,
        producer,
        at,
    }))
}
/// One line of hers as a running turn reads it, when another turn wrote it.
pub(crate) async fn posted(
    conn: &mut SqliteConnection,
    item: i64,
    zone: &str,
) -> Result<Option<String>> {
    let shown = current(conn, item, zone).await?;
    Ok(shown.and_then(|line| line.message["content"].as_str().map(str::to_owned)))
}
pub(super) async fn bind(conn: &mut SqliteConnection, exec: &str, f: &Fragment) -> Result<()> {
    if let Some(event) = f.event {
        // What nobody addressed to Yuki is only in her view: she acts for nobody by it, and its erasure
        // cleans the turns that showed it (`redact_memory_reads`) without taking what they made.
        sqlx::query(
            "INSERT OR IGNORE INTO main_dependencies SELECT ?1,event_id FROM accepted_sources WHERE event_id=?2",
        )
        .bind(exec)
        .bind(event)
        .execute(&mut *conn)
        .await?;
    }
    if let Some(producer) = &f.producer {
        sqlx::query("INSERT OR IGNORE INTO main_dependencies SELECT ?1,e.id FROM events e WHERE e.id IN(SELECT source FROM executions WHERE id=?2 UNION SELECT event FROM main_dependencies WHERE execution=?2) AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)").bind(exec).bind(producer).execute(conn).await?;
    }
    Ok(())
}
/// The messages a turn answers, as history items. They come after its history, so a summary made on its way
/// ends before the first of them.
pub(super) async fn own(conn: &mut SqliteConnection, exec: &str) -> Result<Vec<i64>> {
    Ok(sqlx::query_scalar(
        "SELECT id FROM history_items WHERE source_event IN(
          SELECT event FROM main_inputs WHERE execution=?1 UNION SELECT source FROM executions WHERE id=?1) ORDER BY id",
    )
    .bind(exec)
    .fetch_all(conn)
    .await?)
}
pub(super) async fn head(
    conn: &mut SqliteConnection,
    entry: &str,
    generation: i64,
) -> Result<Option<(String, i64, i64, String)>> {
    Ok(sqlx::query_as("SELECT id,last_item,coverage,summary FROM compact_jobs WHERE entry=? AND generation=? AND state='published' AND summary IS NOT NULL ORDER BY last_item DESC,rowid DESC LIMIT 1").bind(entry).bind(generation).fetch_optional(conn).await?)
}
pub(super) async fn active_checkpoint(
    conn: &mut SqliteConnection,
    id: Option<&str>,
) -> Result<Vec<Value>> {
    let Some(id) = id else {
        return Ok(Vec::new());
    };
    let (coverage,summary):(i64,String)=sqlx::query_as("SELECT coverage,summary FROM compact_jobs WHERE id=? AND state='published' AND summary IS NOT NULL").bind(id).fetch_one(conn).await?;
    Ok(vec![checkpoint(&summary, coverage)])
}
/// A continuation still carries its previously paid bytes. Hold it if its frozen
/// source or adopted checkpoint was withdrawn before the next physical request.
pub async fn stale(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM compact_views v JOIN compact_jobs j ON j.id=v.checkpoint WHERE v.execution=?1 AND j.state!='published')
         OR EXISTS(SELECT 1 FROM compact_view_items f JOIN history_items h ON h.id=f.item LEFT JOIN social_outbound o ON o.id=h.outbound
          WHERE f.execution=?1 AND (f.message IS NULL OR NOT h.visible OR h.revision!=f.revision OR o.recalled))")
        .bind(exec).fetch_one(conn).await?)
}
/// A message as an earlier turn of this window already sent it.
struct Sent {
    revision: i64,
    key: String,
    digest: String,
    message: String,
}
/// What the last turns of this window sent of its history. Those bytes are paid for and cached, so a
/// later turn sends them again as they are, whatever a new message would look like by now.
async fn sent(
    conn: &mut SqliteConnection,
    exec: &str,
    entry: &str,
    generation: i64,
) -> Result<HashMap<i64, Sent>> {
    let earlier: Vec<String> = sqlx::query_scalar(
        "SELECT v.execution FROM main_turns t JOIN compact_views v ON v.execution=t.execution
         WHERE t.conversation=? AND t.window=? AND v.execution!=? ORDER BY v.rowid DESC LIMIT 4",
    )
    .bind(entry)
    .bind(generation)
    .bind(exec)
    .fetch_all(&mut *conn)
    .await?;
    let mut found = HashMap::new();
    for execution in earlier {
        let rows = sqlx::query("SELECT item,revision,source_key,source_hash,message FROM compact_view_items WHERE execution=? AND message IS NOT NULL")
            .bind(execution)
            .fetch_all(&mut *conn)
            .await?;
        for row in rows {
            found.entry(row.try_get("item")?).or_insert(Sent {
                revision: row.try_get("revision")?,
                key: row.try_get("source_key")?,
                digest: row.try_get("source_hash")?,
                message: row.try_get("message")?,
            });
        }
    }
    Ok(found)
}
/// The messages of one sender that stand under one header so far.
struct Open {
    sender: String,
    item: i64,
    start: i64,
    last: i64,
}
impl Open {
    fn takes(&self, sender: &str, at: i64, zone: &str) -> Result<bool> {
        Ok(self.sender == sender
            && self.last <= at
            && at <= self.start + SPAN
            && local(self.start, zone)?.date_naive() == local(at, zone)?.date_naive())
    }
}
/// The stored messages as they are sent, each with how many rows it covers up to its end. A row that
/// joined the one before it stands under that one's header; where that one is gone, under its own.
pub(super) fn merged(rows: impl IntoIterator<Item = (i64, Value)>) -> Vec<(Value, usize)> {
    let mut out: Vec<(Value, usize)> = Vec::new();
    let mut before = None;
    for (place, (item, mut message)) in rows.into_iter().enumerate() {
        let joined = message
            .as_object_mut()
            .and_then(|m| m.remove("joined"))
            .and_then(|v| v.as_i64());
        let line = message["content"]
            .as_str()
            .and_then(|text| text.split_once('\n'))
            .map(|(_, line)| line);
        if joined.is_some()
            && joined == before
            && let Some(line) = line
            && let Some((group, end)) = out.last_mut()
            && let Some(text) = group["content"].as_str()
        {
            group["content"] = json!(format!("{text}\n{line}"));
            *end = place + 1;
        } else {
            out.push((message, place + 1));
        }
        before = Some(item);
    }
    out
}
/// `rows` hold `item` and `message`.
pub(super) fn shown<'a>(
    rows: impl IntoIterator<Item = &'a sqlx::sqlite::SqliteRow>,
) -> Result<Vec<(Value, usize)>> {
    let read = rows
        .into_iter()
        .map(|row| -> Result<(i64, Value)> {
            Ok((
                row.try_get("item")?,
                serde_json::from_str(row.try_get("message")?)?,
            ))
        })
        .collect::<Result<Vec<_>>>()?;
    Ok(merged(read))
}
pub async fn prepare(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    static_program: &str,
    zone: &str,
) -> Result<Vec<Value>> {
    effects::authorize(conn, exec, actor, true).await?;
    let row=sqlx::query("SELECT t.conversation,t.window,x.source,o.kind FROM main_turns t JOIN executions x ON x.id=t.execution LEFT JOIN main_origins o ON o.ref=x.origin WHERE t.execution=?").bind(exec).fetch_one(&mut *conn).await?;
    let entry: String = row.try_get("conversation")?;
    let generation: i64 = row.try_get("window")?;
    // Whatever turn of Yuki's it is, a message's, a notice's, a resumed Work's or her own, Main reads the conversation it
    // is in (upstream `ContextAssembler.assemble`). A child of a Work and a plugin's run have only what they were given.
    let notice: Option<i64> =
        sqlx::query_scalar("SELECT event FROM notification_publications WHERE agent_execution=?")
            .bind(exec)
            .fetch_optional(&mut *conn)
            .await?;
    let asked = row.try_get::<Option<i64>, _>("source")?.or(notice);
    let hers = matches!(
        row.try_get::<Option<&str>, _>("kind")?,
        Some("self" | "schedule" | "work")
    );
    if asked.is_none() && !hers {
        return crate::work::questions::resume_history(conn, exec).await;
    }
    let saved: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM compact_views WHERE execution=?)")
            .bind(exec)
            .fetch_one(&mut *conn)
            .await?;
    if !saved {
        let previous = super::job::current_published(conn, &entry, generation).await?;
        let since = previous.as_ref().map(|p| p.1).unwrap_or(0);
        let prior = previous.as_ref().map(|p| p.0.as_str());
        sqlx::query("INSERT INTO compact_views VALUES(?,?,?,?,?)")
            .bind(exec)
            .bind(&entry)
            .bind(generation)
            .bind(prior)
            .bind(static_program)
            .execute(&mut *conn)
            .await?;
        if let Some(prior) = prior {
            sqlx::query("INSERT OR IGNORE INTO main_dependencies SELECT ?,d.event FROM compact_jobs j JOIN main_dependencies d ON d.execution=j.execution WHERE j.id=?").bind(exec).bind(prior).execute(&mut *conn).await?;
        }
        let ceiling: i64 = sqlx::query_scalar(
            // A group's turn is shown what was said up to now (upstream `prepare_prompt_snapshot`), but nothing
            // after a stop still to be carried out: that belongs to nobody yet.
            "SELECT CASE WHEN ?1 IS NULL THEN coalesce(
               (SELECT min(p.id) FROM stops_waiting s JOIN history_items p ON p.entry=s.entry AND p.source_event>s.event WHERE s.entry=?3),9223372036854775807)
              ELSE coalesce((SELECT CASE WHEN d.scope='group' AND x.source IS NOT NULL THEN coalesce(
               (SELECT min(p.id) FROM stops_waiting s JOIN history_items p ON p.entry=s.entry AND p.source_event>s.event WHERE s.entry=d.id AND p.source_event>?1),
               (SELECT max(id)+1 FROM history_items)) ELSE h.id END
              FROM history_items h JOIN entries d ON d.id=h.entry LEFT JOIN executions x ON x.id=?2 WHERE h.source_event=?1),0) END",
        )
        .bind(asked)
        .bind(exec)
        .bind(&entry)
        .fetch_one(&mut *conn)
        .await?;
        // Whatever was said here, to Yuki or not (upstream `prepare_prompt_snapshot`). What is only read
        // starts nothing: the sources Main answers stay the accepted ones.
        let ids:Vec<i64>=sqlx::query_scalar("SELECT h.id FROM history_items h LEFT JOIN events e ON e.id=h.source_event LEFT JOIN social_outbound o ON o.id=h.outbound LEFT JOIN outbound_windows w ON w.outbound=o.id
          WHERE h.entry=?1 AND h.visible AND h.id>?2 AND h.id<?3 AND (
           (e.id IS NOT NULL AND e.id>coalesce((SELECT max(c.event) FROM session_starts c JOIN events ctrl ON ctrl.id=c.event WHERE ctrl.entry_id=?1 AND c.generation=?4),0))
           OR (o.id IS NOT NULL AND (w.window=?4 OR EXISTS(SELECT 1 FROM notification_publications p WHERE p.delivery_execution=o.namespace AND p.window=?4)))) ORDER BY h.id")
            .bind(&entry).bind(since).bind(ceiling).bind(generation).fetch_all(&mut *conn).await?;
        let own = own(conn, exec).await?;
        let earlier = sent(conn, exec, &entry, generation).await?;
        let mut open: Option<Open> = None;
        for item in ids.into_iter().filter(|id| !own.contains(id)) {
            if let Some(mut f) = current(conn, item, zone).await? {
                bind(conn, exec, &f).await?;
                if let Some(old) = earlier.get(&item).filter(|old| {
                    old.revision == f.revision && old.key == f.key && old.digest == f.digest
                }) {
                    f.message = serde_json::from_str(&old.message)?;
                    open = None;
                } else {
                    open = match (open, f.sender(), f.at) {
                        (Some(group), Some(sender), Some(at))
                            if group.takes(&sender, at, zone)? =>
                        {
                            f.message["joined"] = json!(group.item);
                            Some(Open {
                                item,
                                last: at,
                                ..group
                            })
                        }
                        (_, Some(sender), Some(at)) => Some(Open {
                            sender,
                            item,
                            start: at,
                            last: at,
                        }),
                        _ => None,
                    };
                }
                sqlx::query("INSERT INTO compact_view_items VALUES(?,?,?,?,?,?,?)")
                    .bind(exec)
                    .bind(item)
                    .bind(f.item)
                    .bind(f.revision)
                    .bind(f.key)
                    .bind(f.digest)
                    .bind(f.message.to_string())
                    .execute(&mut *conn)
                    .await?;
            }
        }
    }
    let mut read = messages(conn, exec).await?;
    if asked.is_none() {
        // What a Work asked elsewhere, or before the window it wakes in.
        read.extend(crate::work::questions::resume_history(conn, exec).await?);
    }
    Ok(read)
}
pub(super) async fn messages(conn: &mut SqliteConnection, exec: &str) -> Result<Vec<Value>> {
    let prior: Option<String> =
        sqlx::query_scalar("SELECT checkpoint FROM compact_views WHERE execution=?")
            .bind(exec)
            .fetch_optional(&mut *conn)
            .await?
            .flatten();
    let mut out = active_checkpoint(conn, prior.as_deref()).await?;
    let rows = sqlx::query("SELECT item,message FROM compact_view_items WHERE execution=? AND message IS NOT NULL ORDER BY ordinal")
        .bind(exec)
        .fetch_all(conn)
        .await?;
    out.extend(shown(&rows)?.into_iter().map(|(message, _)| message));
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rows_that_joined_share_one_header_while_the_first_is_there() {
        let row = |item: i64, joined: Option<i64>| {
            let mut message = json!({"role":"user","content":format!("[10:00:0{item}｜a|person:p]\n#{item}>x\ny")});
            if let Some(before) = joined {
                message["joined"] = json!(before);
            }
            (item, message)
        };
        let all = merged([row(1, None), row(2, Some(1)), row(3, Some(2)), row(4, None)]);
        assert_eq!(
            all[0],
            (
                json!({"role":"user","content":"[10:00:01｜a|person:p]\n#1>x\ny\n#2>x\ny\n#3>x\ny"}),
                3
            )
        );
        assert_eq!(all[1].1, 4);
        // The first is gone: the next begins the group under its own header.
        let rest = merged([row(2, Some(1)), row(3, Some(2))]);
        assert_eq!(
            rest,
            [(
                json!({"role":"user","content":"[10:00:02｜a|person:p]\n#2>x\ny\n#3>x\ny"}),
                2
            )]
        );
        let apart = merged([row(1, None), row(3, Some(2))]);
        assert_eq!(apart.len(), 2);
        assert!(apart[1].0.get("joined").is_none());
    }
    #[test]
    fn a_group_lasts_five_minutes_forward_within_one_day() {
        let open = |start: i64, last: i64| Open {
            sender: "a".into(),
            item: 1,
            start,
            last,
        };
        // 2026-09-25T06:02:11Z, and 15:59:30Z, half a minute before midnight in Shanghai.
        let (noon, night, minute) = (1_790_316_131_000, 1_790_351_970_000, 60_000);
        let takes =
            |group: Open, sender: &str, at: i64| group.takes(sender, at, "Asia/Shanghai").unwrap();
        assert!(takes(open(noon, noon), "a", noon + 5 * minute));
        assert!(!takes(open(noon, noon), "a", noon + 5 * minute + 1));
        assert!(!takes(open(noon, noon), "b", noon));
        assert!(!takes(
            open(noon, noon + 4 * minute),
            "a",
            noon + 3 * minute
        ));
        assert!(!takes(open(night, night), "a", night + 2 * minute));
        assert!(takes(open(night, night), "a", night + minute / 4));
    }
}
