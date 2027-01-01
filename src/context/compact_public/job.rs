use super::{INSTRUCTION, checkpoint, hash, history, input_budget, scan, wire};
use crate::{
    Result,
    context::protocol_objects::{self as objects, Round},
    identity::new_id,
    model::{ask::Ask, attempt, chat, wire::Protocol},
    runtime::{execution, main::Config},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

async fn permitted(conn: &mut SqliteConnection, event: i64) -> Result<bool> {
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM events e JOIN entries d ON d.id=e.entry_id JOIN persons p ON p.id=e.raw_actor JOIN persons root ON root.id=coalesce(p.current_root,p.id) WHERE e.id=? AND p.enabled AND root.enabled AND (d.scope='private' OR root.admin))")
        .bind(event).fetch_one(conn).await?)
}
/// Whoever asked for this compaction may no longer have it, or its session is over. Its next step ends it.
#[derive(Debug)]
pub(crate) struct Withdrawn;
impl std::fmt::Display for Withdrawn {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("compact_withdrawn")
    }
}
impl std::error::Error for Withdrawn {}

/// With every dispatch of the compaction `logical` belongs to, a resend and another profile's included, read once
/// more that it still stands in its session and that whoever asked for it still may.
pub(crate) async fn may_send(conn: &mut SqliteConnection, logical: &str) -> Result<()> {
    let job: Option<(Option<i64>, bool)> = sqlx::query_as(
        "SELECT coalesce(m.event,j.asked),j.state='pending'
          AND j.generation=coalesce((SELECT generation FROM main_windows WHERE conversation=j.entry),1)
         FROM compact_jobs j LEFT JOIN compact_manual m ON m.execution=j.execution
         WHERE j.logical=?1",
    )
    .bind(logical)
    .fetch_optional(&mut *conn)
    .await?;
    match job {
        Some((_, false)) => Err(Box::new(Withdrawn)),
        Some((Some(event), _)) if !permitted(conn, event).await? => Err(Box::new(Withdrawn)),
        _ => Ok(()),
    }
}

pub async fn manual(
    conn: &mut SqliteConnection,
    cfg: &Config,
    event: i64,
    focus: &str,
) -> Result<()> {
    let proof = crate::ingress::admit::claim(conn, event).await?;
    let exec = proof["execution"]
        .as_str()
        .ok_or("original manual execution missing")?;
    if sqlx::query_scalar::<_, bool>("SELECT EXISTS(SELECT 1 FROM compact_manual WHERE event=?)")
        .bind(event)
        .fetch_one(&mut *conn)
        .await?
    {
        return Ok(());
    }
    let entry: String = sqlx::query_scalar("SELECT entry_id FROM events WHERE id=?")
        .bind(event)
        .fetch_one(&mut *conn)
        .await?;
    let generation = crate::runtime::main::window(conn, &entry).await?;
    sqlx::query("INSERT INTO compact_manual VALUES(?,?,?)")
        .bind(event)
        .bind(exec)
        .bind(focus)
        .execute(&mut *conn)
        .await?;
    let permitted = permitted(conn, event).await?;
    sqlx::query("INSERT INTO main_turns(execution,conversation,window,ready_after,diagnostic) VALUES(?,?,?,0,?)").bind(exec).bind(&entry).bind(generation).bind((!permitted).then_some("compact_admin_required")).execute(&mut *conn).await?;
    execution::root(
        conn,
        exec,
        cfg.root_slots,
        cfg.max_input_units,
        cfg.root_tool_calls,
    )
    .await?;
    sqlx::query("INSERT OR IGNORE INTO main_dependencies VALUES(?,?)")
        .bind(exec)
        .bind(event)
        .execute(&mut *conn)
        .await?;
    if !permitted {
        answer(conn, exec, crate::commands::GROUP_SESSION).await?;
        sqlx::query("UPDATE executions SET state='held' WHERE id=?")
            .bind(exec)
            .execute(conn)
            .await?;
    }
    Ok(())
}
async fn answer(conn: &mut SqliteConnection, exec: &str, text: &str) -> Result<()> {
    let (event, actor): (i64, String) =
        sqlx::query_as("SELECT source,original_actor FROM executions WHERE id=?")
            .bind(exec)
            .fetch_one(&mut *conn)
            .await?;
    // The result stands whether or not its sender may still be answered.
    if crate::runtime::effects::authorize(conn, exec, &actor, true)
        .await
        .is_err()
    {
        return Ok(());
    }
    crate::commands::reply(conn, event, exec, &actor, text).await
}
async fn finish_manual(conn: &mut SqliteConnection, exec: &str, diagnostic: &str) -> Result<()> {
    answer(
        conn,
        exec,
        match diagnostic {
            "published" => "已压缩当前会话的公共上下文。",
            "no_legal_public_prefix" => "当前会话没有可压缩的公共历史。",
            _ => "本次压缩没有产生有效检查点。",
        },
    )
    .await?;
    sqlx::query("UPDATE main_turns SET diagnostic=?,result=? WHERE execution=?")
        .bind(diagnostic)
        .bind(json!({"kind":"public_compact","diagnostic":diagnostic}).to_string())
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
        .bind(exec)
        .execute(conn)
        .await?;
    Ok(())
}
pub(super) async fn current_published(
    conn: &mut SqliteConnection,
    entry: &str,
    generation: i64,
) -> Result<Option<(String, i64, i64, String)>> {
    let mut head = history::head(conn, entry, generation).await?;
    while let Some((ref id, _, _, _)) = head {
        if valid(conn, id).await? {
            break;
        }
        sqlx::query("WITH RECURSIVE chain(id) AS(SELECT ? UNION SELECT j.id FROM compact_jobs j JOIN chain c ON j.prior_checkpoint=c.id) UPDATE compact_jobs SET summary=NULL,state='invalid',diagnostic='source_version_changed' WHERE id IN chain").bind(id).execute(&mut *conn).await?;
        head = history::head(conn, entry, generation).await?;
    }
    Ok(head)
}
async fn valid(conn: &mut SqliteConnection, id: &str) -> Result<bool> {
    let rows=sqlx::query("WITH RECURSIVE chain(id) AS(SELECT ? UNION SELECT j.prior_checkpoint FROM compact_jobs j JOIN chain c ON j.id=c.id WHERE j.prior_checkpoint IS NOT NULL) SELECT f.item,f.revision,f.source_hash,f.source_key FROM compact_fragments f JOIN chain ON f.job=chain.id ORDER BY f.ordinal").bind(id).fetch_all(&mut *conn).await?;
    if rows.is_empty() {
        return Ok(false);
    }
    for row in rows {
        let Some(f) = history::current(conn, row.try_get("item")?, "UTC").await? else {
            return Ok(false);
        };
        if f.revision != row.try_get::<i64, _>("revision")?
            || f.digest != row.try_get::<String, _>("source_hash")?
            || f.key != row.try_get::<String, _>("source_key")?
        {
            return Ok(false);
        }
    }
    Ok(true)
}
/// One writer transaction publishes the stored paid response. It does not reserve the
/// next normal turn, so exhaustion of the root cannot roll back a successful publication.
pub async fn recover(
    conn: &mut SqliteConnection,
    cfg: &Config,
    exec: &str,
    actor: &str,
) -> Result<Option<Value>> {
    let row=sqlx::query("SELECT j.id,j.logical,j.entry,j.generation,j.prior_checkpoint,j.asked,p.state,p.response,p.diagnostic,p.hop FROM compact_jobs j LEFT JOIN model_attempts p ON p.logical=j.logical WHERE j.execution=? AND j.state='pending' ORDER BY j.rowid DESC,p.ordinal DESC LIMIT 1").bind(exec).fetch_optional(&mut *conn).await?;
    let Some(row) = row else { return Ok(None) };
    let id: String = row.try_get("id")?;
    let logical: String = row.try_get("logical")?;
    let state: Option<String> = row.try_get("state")?;
    let manual_event: Option<i64> =
        sqlx::query_scalar("SELECT event FROM compact_manual WHERE execution=?")
            .bind(exec)
            .fetch_optional(&mut *conn)
            .await?;
    let authorized = match manual_event.or(row.try_get("asked")?) {
        Some(event) => permitted(conn, event).await?,
        None => true,
    };
    // What was only refused was never answered: withdrawn since, it ends as one that was not sent.
    let Some(state) = state.filter(|state| authorized || state != "rejected") else {
        if !authorized {
            sqlx::query("UPDATE compact_jobs SET state='rejected',diagnostic='compact_admin_required' WHERE id=? AND state='pending'")
                .bind(&id)
                .execute(&mut *conn)
                .await?;
            if manual_event.is_some() {
                crate::runtime::main::hold_original(conn, exec, "compact_admin_required").await?;
                return Ok(Some(Value::Null));
            }
            return Ok(Some(json!({"compact_committed":true})));
        }
        return Ok(Some(
            json!({"compact":true,"logical":logical,"actor":actor,"task":null}),
        ));
    };
    let (entry, generation): (String, i64) = (row.try_get("entry")?, row.try_get("generation")?);
    let prior = row.try_get::<Option<String>, _>("prior_checkpoint")?;
    // The summary is read as the hop that answered it.
    let answering = crate::model::chain::hop(
        cfg,
        usize::try_from(row.try_get::<Option<i64>, _>("hop")?.unwrap_or(0))?,
    )?;
    let summary = if matches!(state.as_str(), "response" | "paired") {
        wire::summary(answering.protocol, row.try_get("response")?).ok()
    } else {
        None
    };
    let generation_ok: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM main_windows WHERE conversation=? AND generation=?)",
    )
    .bind(&entry)
    .bind(generation)
    .fetch_one(&mut *conn)
    .await?;
    let previous = current_published(conn, &entry, generation)
        .await?
        .map(|h| h.0);
    let published = authorized
        && summary.is_some()
        && generation_ok
        && previous == prior
        && valid(conn, &id).await?;
    sqlx::query(
        "UPDATE compact_jobs SET state=?,summary=?,diagnostic=? WHERE id=? AND state='pending'",
    )
    .bind(if published { "published" } else { "rejected" })
    .bind(if published { summary } else { None })
    .bind(
        (!published)
            .then(|| format!("paid:{state}; original source, summary or checkpoint unavailable")),
    )
    .bind(&id)
    .execute(&mut *conn)
    .await?;
    if manual_event.is_some() {
        finish_manual(
            conn,
            exec,
            if published {
                "published"
            } else {
                "public_candidate_rejected"
            },
        )
        .await?;
        return Ok(Some(Value::Null));
    }
    Ok(Some(json!({"compact_committed":true})))
}
/// `shape` is the hop whose protocol the Main body is in, and whose limits it must fit; P's
/// own request is built for the head from its logical request, and walks the head's chain.
#[allow(clippy::too_many_arguments)]
pub async fn consider(
    conn: &mut SqliteConnection,
    cfg: &Config,
    shape: &Config,
    exec: &str,
    actor: &str,
    body: &mut Value,
    structured: bool,
    measure: crate::context::trigger::Measure,
) -> Result<Option<Value>> {
    let manual: Option<(i64, Option<String>)> =
        sqlx::query_as("SELECT event,focus FROM compact_manual WHERE execution=?")
            .bind(exec)
            .fetch_optional(&mut *conn)
            .await?;
    if let Some((event, _)) = &manual
        && !permitted(conn, *event).await?
    {
        crate::runtime::main::hold_original(conn, exec, "compact_admin_required").await?;
        return Ok(Some(Value::Null));
    }
    let manual = manual.map(|(_, focus)| focus.unwrap_or_default());
    // Yuki was asked for one in this turn. It is made here and the turn goes on; it has no answer of its own.
    let mut wish = crate::commands::wishes::compaction(conn, exec).await?;
    if let Some((id, event, _)) = &wish
        && !permitted(conn, *event).await?
    {
        crate::commands::wishes::compacted(conn, *id, false).await?;
        wish = None;
    }
    let asked = manual.is_some() || wish.is_some();
    let limit = input_budget(
        shape.max_input_tokens,
        shape.context_window,
        u64::try_from(shape.max_output)?,
    );
    let view = sqlx::query(
        "SELECT entry,generation,checkpoint,static_program FROM compact_views WHERE execution=?",
    )
    .bind(exec)
    .fetch_optional(&mut *conn)
    .await?;
    let Some(view) = view else {
        if limit.is_some_and(|l| wire::estimate(shape, body) > l) {
            return Err("model_request_capacity".into());
        }
        return Ok(None);
    };
    let entry: String = view.try_get("entry")?;
    let generation: i64 = view.try_get("generation")?;
    let same_window: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM main_windows WHERE conversation=? AND generation=?)",
    )
    .bind(&entry)
    .bind(generation)
    .fetch_one(&mut *conn)
    .await?;
    if !same_window {
        // A Work, a schedule or a turn of Yuki's own goes on through a reset of its conversation, with what it read.
        let asked: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM executions WHERE id=?1 AND source IS NOT NULL)
             OR EXISTS(SELECT 1 FROM notification_publications WHERE agent_execution=?1)",
        )
        .bind(exec)
        .fetch_one(&mut *conn)
        .await?;
        if manual.is_none() && !asked {
            if limit.is_some_and(|l| wire::estimate(shape, body) > l) {
                return Err("model_request_capacity".into());
            }
            return Ok(None);
        }
        if manual.is_some() {
            finish_manual(conn, exec, "window_reset").await?;
        } else {
            crate::runtime::main::hold_original(conn, exec, "window_reset").await?;
        }
        return Ok(Some(Value::Null));
    }
    let previous = current_published(conn, &entry, generation).await?;
    let prior = view.try_get::<Option<String>, _>("checkpoint")?;
    if !asked && previous.as_ref().map(|h| h.0.as_str()) == prior.as_deref() {
        let tokens = wire::estimate(shape, body);
        if !measure.due(cfg, tokens) && limit.is_none_or(|l| tokens <= l) {
            return Ok(None);
        }
    }
    let original = head_and_items(conn, exec, &view).await?;
    let fragments=sqlx::query("SELECT ordinal,item,revision,source_key,source_hash,message FROM compact_view_items WHERE execution=? AND message IS NOT NULL ORDER BY ordinal").bind(exec).fetch_all(&mut *conn).await?;
    let last = previous.as_ref().map_or(0, |h| h.1);
    let latest = previous.as_ref().map(|h| h.0.as_str());
    let upper = fragments
        .last()
        .map(|r| r.try_get::<i64, _>("item"))
        .transpose()?
        .unwrap_or(0);
    let usable = latest == prior.as_deref() || last <= upper;
    let checkpoint_messages = if usable {
        history::active_checkpoint(conn, latest).await?
    } else {
        Vec::new()
    };
    let rows: Vec<_> = fragments
        .iter()
        .filter(|r| r.get::<i64, _>("item") > last)
        .collect();
    // A message may hold several rows: `ends` says how many are behind each message's end.
    let (items, ends): (Vec<Value>, Vec<usize>) =
        history::shown(rows.iter().copied())?.into_iter().unzip();
    let first = history::own(conn, exec).await?.first().copied();
    let mut foldable = 0;
    for end in &ends {
        let item: i64 = rows[end - 1].try_get("item")?;
        if first.is_some_and(|first| item > first) {
            break;
        }
        foldable += 1;
    }
    let p = shape.protocol;
    let mut opaque = wire::opaque(p, body);
    // What only its provider can read back never moves behind another prefix: as with a private compaction, the
    // turn goes on from its recorded rounds.
    let rounds = if opaque {
        objects::history(conn, exec, cfg, shape).await?
    } else {
        Vec::new()
    };
    let mut actual = carried(
        conn,
        p,
        body,
        latest,
        prior.as_deref(),
        &original,
        &fragments,
    )
    .await?;
    if usable && latest != prior.as_deref() {
        let mut after = checkpoint_messages.clone();
        after.extend(items.clone());
        if !opaque {
            let before = actual.as_deref().ok_or("original public prefix changed")?;
            wire::replace(body, p, before, &after)?;
            actual = Some(after);
        } else if made_by(conn, latest, exec).await?
            && let Some(before) = actual.as_deref().filter(|before| *before != after)
            && let Some(mut moved) = portable(p, body, before.len(), &rounds)?
        {
            wire::replace(&mut moved, p, before, &after)?;
            *body = moved;
            actual = Some(after);
            opaque = false;
        }
    }
    let tokens = wire::estimate(shape, body);
    let hard = limit.is_some_and(|l| tokens > l);
    if !asked && !hard && !measure.due(cfg, tokens) {
        return Ok(None);
    }
    let focus = manual
        .as_deref()
        .or(wish.as_ref().map(|(_, _, focus)| focus.as_str()))
        .unwrap_or("");
    let static_program: String = view.try_get("static_program")?;
    let mut leading = vec![json!({"role":"system","content":static_program})];
    leading.extend(checkpoint_messages);
    // Whether Main needs P is judged with the limits of the hop it is sent to; P's own prefix
    // with those of the hop P is sent to.
    // One stretch of history is bought once in a turn, whatever came back for it.
    let bought: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM compact_jobs WHERE execution=? AND generation=? AND prior_checkpoint IS ?)",
    )
    .bind(exec)
    .bind(generation)
    .bind(latest)
    .fetch_one(&mut *conn)
    .await?;
    // The body as the new chain would go on from it.
    let next = match &actual {
        Some(prefix) if opaque => portable(p, body, prefix.len(), &rounds)?,
        _ if opaque => None,
        _ => Some(body.clone()),
    };
    let chosen = if usable && foldable > 0 && next.is_some() && !bought && !structured {
        let manifest = crate::tools::registry::pinned(conn, exec, cfg).await?;
        let mut frame = chat::frame(None, manifest.declarations());
        frame["stream"] = json!(false);
        if crate::model::chain::chained(cfg) {
            public_request(cfg, &frame, &leading, &items[..foldable], focus)?
        } else {
            scan(
                &wire::base(shape, body),
                &leading,
                &items[..foldable],
                focus,
                limit,
            )?
            .map(|cut| -> Result<_> {
                let ask = public_ask(cfg, &frame, &leading, &items[..cut], focus);
                let body = ask.encode(&ask.hop(cfg))?;
                Ok((cut, ask, body))
            })
            .transpose()?
        }
    } else {
        None
    };
    let Some((cut, ask, raw)) = chosen else {
        if let Some((wish, ..)) = &wish {
            crate::commands::wishes::compacted(conn, *wish, false).await?;
        }
        if manual.is_some() {
            finish_manual(conn, exec, "no_legal_public_prefix").await?;
            return Ok(Some(Value::Null));
        }
        if hard {
            return Err("model_request_capacity".into());
        }
        return Ok(None);
    };
    // An older installation's own limit asks for no such price, except where the new chain gives up what only the
    // provider can read back: that is not worth a P that leaves the next request to E all the same.
    let trigger = crate::context::trigger::watermark(cfg)
        .or_else(|| cfg.compact_soft_tokens.filter(|_| opaque));
    if !asked
        && !hard
        && let Some(trigger) = trigger
    {
        // Price the next normal request, including its actual private tail.
        // A cut that cannot fit even with an empty summary goes to E.
        let mut following = next.unwrap_or_else(|| body.clone());
        let before = actual.unwrap_or_default();
        let mut after = vec![checkpoint("", rows[ends[cut - 1] - 1].try_get("item")?)];
        after.extend_from_slice(&items[cut..]);
        if wire::replace(&mut following, shape.protocol, &before, &after).is_err()
            || wire::estimate(shape, &following) >= trigger
        {
            return Ok(None);
        }
    }
    let selected = &rows[..ends[cut - 1]];
    // Asking again for a compaction brings nothing new to compact.
    let wishes: Vec<i64> = sqlx::query_scalar(
        "SELECT h.id FROM history_items h JOIN compact_manual m ON m.event=h.source_event WHERE h.entry=?",
    )
    .bind(&entry)
    .fetch_all(&mut *conn)
    .await?;
    let stamp = json!([
        entry,
        generation,
        latest,
        cfg.contract(),
        focus,
        hash(&json!(static_program)),
        selected
            .iter()
            .filter(|r| !wishes.contains(&r.get::<i64, _>("item")))
            .map(|r| json!([
                r.get::<i64, _>("item"),
                r.get::<i64, _>("revision"),
                r.get::<String, _>("source_hash")
            ]))
            .collect::<Vec<_>>()
    ]);
    let source_hash = hash(&stamp);
    let exists:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM compact_jobs WHERE entry=? AND generation=? AND source_hash=?)").bind(&entry).bind(generation).bind(&source_hash).fetch_one(&mut *conn).await?;
    if exists {
        if let Some((wish, ..)) = &wish {
            crate::commands::wishes::compacted(conn, *wish, false).await?;
        }
        if manual.is_some() {
            finish_manual(conn, exec, "original_public_candidate_already_recorded").await?;
            return Ok(Some(Value::Null));
        }
        if hard {
            return Err("model_request_capacity".into());
        }
        return Ok(None);
    }
    if let Some((wish, ..)) = &wish {
        crate::commands::wishes::compacted(conn, *wish, true).await?;
    }
    let id = new_id(conn).await?;
    let logical = format!("compact:{id}");
    let activation = format!("P:{id}");
    let raw = raw.to_string();
    let ask = crate::model::chain::keep(cfg, &ask)?;
    // The public compaction belongs to the chain it compacts; publishing it starts the next.
    let chain = attempt::main_chain(conn, exec).await?;
    execution::activate(conn, exec, &activation, &cfg.contract()).await?;
    attempt::apply(
        conn,
        &attempt::Action::Reserve(attempt::Reservation {
            activation,
            logical: logical.clone(),
            input: i64::try_from(raw.len())?,
            output: cfg.max_output,
            safe_rate_limit_once: false,
            native_tools: cfg.native_web_search,
            request: raw,
            kind: Some(attempt::RequestKind::PublicCompact),
            chain: Some(chain),
            task: Some(attempt::main_task(cfg)),
            continuation: None,
            ask,
        }),
    )
    .await?;
    let coverage = selected
        .iter()
        .filter_map(|r| {
            r.get::<String, _>("source_key")
                .strip_prefix("event:")
                .and_then(|v| v.parse::<i64>().ok())
        })
        .max()
        .or(previous.as_ref().map(|h| h.2))
        .unwrap_or(0);
    sqlx::query("INSERT INTO compact_jobs(id,execution,entry,generation,prior_checkpoint,source_hash,profile,coverage,last_item,logical,focus,asked,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'pending')").bind(&id).bind(exec).bind(entry).bind(generation).bind(latest).bind(source_hash).bind(cfg.contract()).bind(coverage).bind(selected.last().unwrap().get::<i64,_>("item")).bind(&logical).bind(focus).bind(wish.as_ref().map(|(_, event, _)| *event)).execute(&mut *conn).await?;
    for (ord, r) in selected.iter().enumerate() {
        sqlx::query("INSERT INTO compact_fragments VALUES(?,?,?,?,?,?,?)")
            .bind(&id)
            .bind(i64::try_from(ord)?)
            .bind(r.get::<i64, _>("item"))
            .bind(r.get::<i64, _>("revision"))
            .bind(r.get::<String, _>("source_key"))
            .bind(r.get::<String, _>("source_hash"))
            .bind(r.get::<String, _>("message"))
            .execute(&mut *conn)
            .await?;
    }
    Ok(Some(
        json!({"compact":true,"logical":logical,"actor":actor,"task":null}),
    ))
}
async fn made_by(conn: &mut SqliteConnection, id: Option<&str>, exec: &str) -> Result<bool> {
    Ok(
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM compact_jobs WHERE id=? AND execution=?)")
            .bind(id)
            .bind(exec)
            .fetch_one(conn)
            .await?,
    )
}

/// The public prefix the body really has. A turn that compacted more than once was last sent the checkpoint
/// before the latest, so it is looked for from the latest back to the one the turn `began` with.
async fn carried(
    conn: &mut SqliteConnection,
    p: Protocol,
    body: &Value,
    latest: Option<&str>,
    began: Option<&str>,
    original: &[Value],
    fragments: &[sqlx::sqlite::SqliteRow],
) -> Result<Option<Vec<Value>>> {
    let holds = |prefix: &[Value]| wire::replace(&mut body.clone(), p, prefix, prefix).is_ok();
    let mut at = latest.map(str::to_owned);
    while at.as_deref() != began {
        let Some(id) = at else { break };
        let row = sqlx::query(
            "SELECT coverage,summary,last_item,prior_checkpoint FROM compact_jobs WHERE id=? AND summary IS NOT NULL",
        )
        .bind(id)
        .fetch_optional(&mut *conn)
        .await?;
        let Some(row) = row else { break };
        let last: i64 = row.try_get("last_item")?;
        let mut prefix = vec![checkpoint(
            row.try_get("summary")?,
            row.try_get("coverage")?,
        )];
        let kept: Vec<_> = fragments
            .iter()
            .filter(|row| row.get::<i64, _>("item") > last)
            .collect();
        prefix.extend(
            history::shown(kept)?
                .into_iter()
                .map(|(message, _)| message),
        );
        if holds(&prefix) {
            return Ok(Some(prefix));
        }
        at = row.try_get("prior_checkpoint")?;
    }
    Ok(holds(original).then(|| original.to_vec()))
}

/// The body with every recorded round behind its `public` first turns as the evidence a new chain carries. What
/// people said and showed in between stays. None when it holds an answer that is on no record.
fn portable(p: Protocol, body: &Value, public: usize, rounds: &[Round]) -> Result<Option<Value>> {
    let parts = objects::parts(p, body)?;
    let spoken = |part: &Value| {
        part["role"] == "system"
            || part["role"] == "user"
                && part["block"]["type"] != "tool_result"
                && part["parts"].as_array().is_none_or(|parts| {
                    parts
                        .iter()
                        .all(|part| part.get("functionResponse").is_none())
                })
    };
    let leading = if p.is_chat() {
        parts
            .iter()
            .take_while(|part| part["role"] == "system")
            .count()
    } else {
        0
    };
    let mut at = (leading + public).min(parts.len());
    let mut out = parts[..at].to_vec();
    let mut left = rounds;
    while at < parts.len() {
        let found = left.iter().enumerate().find_map(|(index, round)| {
            // The images of a result follow it as something said, and are not part of the answer.
            let end = round
                .parts
                .iter()
                .rposition(|part| !spoken(part))
                .map_or(0, |last| last + 1);
            [&round.parts[..end], &round.portable[..]]
                .into_iter()
                .find(|form| !form.is_empty() && parts[at..].starts_with(form))
                .map(|form| (index, form.len(), &round.portable))
        });
        if let Some((index, length, evidence)) = found {
            out.extend_from_slice(evidence);
            at += length;
            left = &left[index + 1..];
        } else if spoken(&parts[at]) {
            out.push(parts[at].clone());
            at += 1;
        } else {
            return Ok(None);
        }
    }
    let moved = objects::body_with(p, body, &out)?;
    Ok((!wire::opaque(p, &moved)).then_some(moved))
}

/// P's own logical request over its leading messages and public items, ending in its instruction.
fn public_ask(cfg: &Config, frame: &Value, leading: &[Value], items: &[Value], focus: &str) -> Ask {
    let mut messages = leading.to_vec();
    messages.extend_from_slice(items);
    messages.push(json!({"role":"user","content":if focus.is_empty(){INSTRUCTION.into()}else{format!("{INSTRUCTION}\n整理重点：{focus}")}}));
    let mut layout = frame.clone();
    layout["messages"] = json!(messages);
    Ask {
        layout,
        task: None,
        native: cfg.native_web_search,
        media: vec![],
    }
}

/// How many public items P covers on a chained route, its logical request, and the body its
/// first hop sends. P carries no provider state, so its first hop is the head: the prefix is
/// counted with the head's encoder and limit as the oracle counts it, then the head admits the
/// exact body by the rule every hop passes, a shorter prefix at a time.
fn public_request(
    cfg: &Config,
    frame: &Value,
    leading: &[Value],
    items: &[Value],
    focus: &str,
) -> Result<Option<(usize, Ask, Value)>> {
    let whole = public_ask(cfg, frame, leading, items, focus);
    let sending = whole.hop(cfg);
    let base = wire::base(&sending, &whole.encode(&sending)?);
    let limit = input_budget(
        sending.max_input_tokens,
        sending.context_window,
        u64::try_from(sending.max_output)?,
    );
    let Some(mut cut) = scan(&base, leading, items, focus, limit)? else {
        return Ok(None);
    };
    while cut > 0 {
        let ask = public_ask(cfg, frame, leading, &items[..cut], focus);
        match crate::model::chain::first(cfg, &ask, crate::model::chain::finished)? {
            Ok((body, _)) => return Ok(Some((cut, ask, body))),
            Err(crate::model::chain::Refusal::Capacity) => cut -= 1,
            Err(_) => return Ok(None),
        }
    }
    Ok(None)
}
async fn head_and_items(
    conn: &mut SqliteConnection,
    exec: &str,
    view: &sqlx::sqlite::SqliteRow,
) -> Result<Vec<Value>> {
    let prior: Option<String> = view.try_get("checkpoint")?;
    let mut original = Vec::new();
    if let Some(id) = prior {
        let row = sqlx::query(
            "SELECT coverage,summary FROM compact_jobs WHERE id=? AND summary IS NOT NULL",
        )
        .bind(id)
        .fetch_optional(&mut *conn)
        .await?
        .ok_or("adopted checkpoint unavailable")?;
        original.push(checkpoint(
            row.try_get("summary")?,
            row.try_get("coverage")?,
        ));
    }
    let recorded = sqlx::query("SELECT item,message FROM compact_view_items WHERE execution=? AND message IS NOT NULL ORDER BY ordinal")
        .bind(exec)
        .fetch_all(conn)
        .await?;
    original.extend(
        history::shown(&recorded)?
            .into_iter()
            .map(|(message, _)| message),
    );
    Ok(original)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn head(max_input: Option<u64>) -> Config {
        let profile = |id: &str, fallbacks: Vec<Value>| {
            json!({"endpoint":format!("http://127.0.0.1:9/{id}"),"model":format!("{id}-model"),
                "name":"Yuki","merge_ms":0,"root_slots":4,"max_input_units":100000,"max_output":100,
                "max_input_tokens":max_input,"profile_binding":{"id":id,"credential_hash":id,
                    "fallbacks":fallbacks,"profile":{"id":id,"provider":"fixture","capabilities":["tools"],
                        "default_max_output_tokens":100,"timeout_seconds":10.0}}})
        };
        serde_json::from_value(profile("head", vec![profile("backup", vec![])])).unwrap()
    }

    /// The compaction was sent once, and its provider certainly did not take it.
    const REFUSED: &str = r#"INSERT INTO root_budgets(root,max_requests,max_units) VALUES('turn-3',4,100000);
     INSERT INTO model_requests(id,activation,ordinal,root,estimated_input,max_output,retry_unbilled,native_tools,request_json)
      VALUES('compact:job','main:turn-3',0,'turn-3',1,128,0,0,'{"messages":[]}');
     INSERT INTO model_attempts(id,logical,ordinal,state,refusal,not_accepted) VALUES('refused','compact:job',0,'rejected','unavailable',1);"#;

    #[tokio::test]
    async fn a_compaction_is_not_sent_once_its_sender_may_no_longer_have_it() {
        crate::commands::tests::opened("compact-right", async |db| {
            sqlx::raw_sql(
                r#"UPDATE entries SET scope='group',actor_stage=NULL,bot_stage=NULL,space='["qq","qq","701"]' WHERE id='private';
                 INSERT INTO compact_jobs(id,execution,entry,generation,source_hash,profile,coverage,last_item,logical,asked,state)
                  VALUES('job','turn-3','private',1,'h','p',1,1,'compact:job',3,'pending');"#,
            )
            .execute(&mut *db)
            .await?;
            let cfg = head(None);
            may_send(db, "compact:job").await?;
            let step = recover(db, &cfg, "turn-3", "actor").await?.unwrap();
            assert_eq!(step["logical"], "compact:job");
            // Its first send is refused, and before the next one the right to it is gone.
            sqlx::raw_sql(REFUSED).execute(&mut *db).await?;
            may_send(db, "compact:job").await?;
            sqlx::query("UPDATE persons SET admin=0").execute(&mut *db).await?;
            assert!(may_send(db, "compact:job").await.unwrap_err().is::<Withdrawn>());
            let step = recover(db, &cfg, "turn-3", "actor").await?.unwrap();
            assert_eq!(step, json!({"compact_committed":true}));
            // Nothing is left to resume before the turn's next request.
            let closed: Vec<String> = sqlx::query_scalar("SELECT logical FROM closed_local_compacts")
                .fetch_all(&mut *db)
                .await?;
            assert_eq!(closed, ["compact:job"]);
            Ok(())
        })
        .await;
    }

    #[tokio::test]
    async fn a_compaction_is_not_sent_once_its_session_is_over() {
        crate::commands::tests::opened("compact-window", async |db| {
            sqlx::raw_sql(
                r#"UPDATE executions SET state='running' WHERE id='turn-3';
                 INSERT INTO main_windows(conversation,generation) VALUES('private',1);
                 INSERT INTO main_turns(execution,conversation,window,ready_after) VALUES('turn-3','private',1,0);
                 INSERT INTO compact_manual(event,execution,focus) VALUES(3,'turn-3','');
                 INSERT INTO compact_views(execution,entry,generation,static_program) VALUES('turn-3','private',1,'');
                 INSERT INTO compact_jobs(id,execution,entry,generation,source_hash,profile,coverage,last_item,logical,state)
                  VALUES('job','turn-3','private',1,'h','p',1,1,'compact:job','pending');"#,
            )
            .execute(&mut *db)
            .await?;
            may_send(db, "compact:job").await?;
            sqlx::raw_sql(REFUSED).execute(&mut *db).await?;
            may_send(db, "compact:job").await?;
            // `/ai new` while the request waits to be sent again.
            sqlx::query("UPDATE main_windows SET generation=2")
                .execute(&mut *db)
                .await?;
            assert!(may_send(db, "compact:job").await.unwrap_err().is::<Withdrawn>());
            // The step that follows has nothing to resume and ends the command.
            let cfg = head(None);
            assert_eq!(recover(db, &cfg, "turn-3", "actor").await?, None);
            let mut body = json!({"messages":[]});
            let measure = crate::context::trigger::Measure::default();
            let step = consider(db, &cfg, &cfg, "turn-3", "actor", &mut body, false, measure);
            assert_eq!(step.await?, Some(Value::Null));
            let ended: (String, String) = sqlx::query_as(
                "SELECT x.state,t.diagnostic FROM executions x JOIN main_turns t ON t.execution=x.id WHERE x.id='turn-3'",
            )
            .fetch_one(&mut *db)
            .await?;
            assert_eq!(ended, ("completed".to_owned(), "window_reset".to_owned()));
            let closed: i64 = sqlx::query_scalar("SELECT count(*) FROM closed_local_compacts")
                .fetch_one(&mut *db)
                .await?;
            assert_eq!(closed, 1);
            Ok(())
        })
        .await;
    }

    #[tokio::test]
    async fn the_checkpoint_a_body_really_has_is_found_after_a_second_one() {
        crate::commands::tests::opened("compact-carried", async |db| {
            let said = |text: &str| json!({"role":"user","content":text});
            sqlx::raw_sql(
                r#"INSERT INTO compact_jobs(id,execution,entry,generation,prior_checkpoint,source_hash,profile,coverage,last_item,logical,state,summary)
                  VALUES('one','turn-3','private',1,NULL,'h1','p',1,1,'compact:one','published','first'),
                   ('two','turn-3','private',1,'one','h2','p',2,2,'compact:two','published','second');
                 INSERT INTO compact_view_items(execution,ordinal,item,revision,source_key,source_hash,message)
                  SELECT 'turn-3',value,value,1,'event:'||value,'h',json_object('role','user','content','item '||value)
                  FROM json_each('[1,2,3]');"#,
            )
            .execute(&mut *db)
            .await?;
            let items = sqlx::query("SELECT item,message FROM compact_view_items ORDER BY ordinal")
                .fetch_all(&mut *db)
                .await?;
            let original = vec![said("item 1"), said("item 2"), said("item 3")];
            let first = vec![checkpoint("first", 1), said("item 2"), said("item 3")];
            let second = vec![checkpoint("second", 2), said("item 3")];
            // What this turn was sent last, whatever has been published since.
            for prefix in [&original, &first, &second] {
                let mut messages = prefix.clone();
                messages.push(said("now"));
                let body = json!({"messages":messages});
                let found = carried(db, Protocol::Chat, &body, Some("two"), None, &original, &items);
                assert_eq!(found.await?.as_ref(), Some(prefix));
            }
            let changed = json!({"messages":[said("item 2")]});
            let found = carried(db, Protocol::Chat, &changed, Some("two"), None, &original, &items);
            assert_eq!(found.await?, None);
            Ok(())
        })
        .await;
    }

    #[test]
    fn a_new_chain_goes_on_from_recorded_rounds_and_keeps_what_was_said() {
        let said = |text: &str| json!({"role":"user","content":text});
        let image = json!({"role":"user","content":[{"type":"input_image","image_url":"data:image/png;base64,AAAA"}]});
        let call = json!({"type":"function_call","call_id":"one","name":"send","arguments":"{}"});
        let output = json!({"type":"function_call_output","call_id":"one","output":"sent"});
        let thought = json!({"type":"reasoning","id":"r","encrypted_content":"sealed"});
        let evidence = said("evidence");
        let round = Round {
            logical: "1".into(),
            parts: vec![thought.clone(), call.clone(), output.clone(), image.clone()],
            portable: vec![evidence.clone()],
            calls: true,
        };
        let native =
            json!({"input":[said("public"),said("now"),thought,call,output,image,said("later")]});
        let p = Protocol::OpenaiResponses;
        let moved = portable(p, &native, 1, std::slice::from_ref(&round))
            .unwrap()
            .unwrap();
        let expected = json!({"input":[said("public"),said("now"),evidence,image,said("later")]});
        assert_eq!(moved, expected);
        // It is the same the second time, and an answer nobody recorded is not left out silently.
        assert_eq!(
            portable(p, &moved, 1, std::slice::from_ref(&round)).unwrap(),
            Some(expected)
        );
        assert_eq!(portable(p, &native, 1, &[]).unwrap(), None);
    }

    #[test]
    fn a_public_compaction_takes_a_prefix_its_own_first_hop_admits() {
        let mut frame = chat::frame(None, vec![]);
        frame["stream"] = json!(false);
        let leading = vec![json!({"role":"system","content":"static program"})];
        let items: Vec<Value> = (0..6)
            .map(|i| json!({"role":"user","content":format!("{i} {}", "y".repeat(400))}))
            .collect();
        let roomy = head(None);
        let size = |cut: usize| {
            let ask = public_ask(&roomy, &frame, &leading, &items[..cut], "");
            wire::estimate(&roomy, &ask.encode(&ask.hop(&roomy)).unwrap())
        };
        // The head holds three items and not four; the hop that answered Main could hold them all.
        let small = head(Some((size(3) + size(4)) / 2));
        let (cut, ask, body) = public_request(&small, &frame, &leading, &items, "")
            .unwrap()
            .unwrap();
        let limit = input_budget(small.max_input_tokens, small.context_window, 100).unwrap();
        assert!((1..items.len()).contains(&cut), "{cut}");
        assert!(wire::estimate(&ask.hop(&small), &body) <= limit);
    }
}
