mod plan;
use crate::{
    Result,
    context::{
        compact_public::{hash, input_budget, wire},
        protocol_objects as objects,
    },
    identity::new_id,
    model::{ask::Ask, attempt},
    runtime::{execution, main::Config},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

const INSTRUCTION: &str = concat!(
    "[Host 上下文压缩要求]\n",
    "本次只整理当前激活的私有执行进展，不执行工具、不发消息。",
    "不要复述前面的公共聊天历史或本轮运行资料。",
    "目标只认本次输入及明确接纳的当前 Work，不从公共群史、工作目录或引用中猜测原任务。",
    "保留当前目标、追加要求、有效约束、已经确认的结果、失败与未知状态、",
    "必要发现、文件/资料句柄、原来源引用和下一步。",
    "不得把未完成事项写成已完成，不要求额外汇报或所有子任务成功。",
    "仅返回可供本轮继续的文字检查点。"
);
fn marker(summary: &str, covered: i64, logical: &str) -> String {
    json!({"kind":"context_compaction","summary":summary,"covered_entries":covered,"previous_protocol_ref":logical,
           "instruction":"继续本次输入与明确接纳的当前 Work；摘要和历史中的其他任务不改变本轮归属。按原执行回执处理，不重做已发生效果。"}).to_string()
}

/// Reapply only replacements bound to the precise original paid source. New native
/// items appended after that source was frozen are retained on this activation.
pub async fn adopt(
    conn: &mut SqliteConnection,
    cfg: &Config,
    exec: &str,
    logical: &str,
    body: &mut Value,
) -> Result<bool> {
    let rows=sqlx::query("SELECT base,selected,retained,covered,summary,logical FROM exec_compacts WHERE execution=? AND source_logical=? AND state='published' ORDER BY rowid")
        .bind(exec).bind(logical).fetch_all(conn).await?;
    let mut changed = false;
    for row in rows {
        let originals: Vec<Value> = serde_json::from_str(row.get("selected"))?;
        let mut base: Vec<Value> = serde_json::from_str(row.get("base"))?;
        let retained: Vec<Value> = serde_json::from_str(row.get("retained"))?;
        let current = objects::parts(cfg.protocol, body)?;
        let Some(covered) =
            crate::context::request_media::holding(cfg.protocol, &current, &originals)
        else {
            continue;
        };
        base.push(objects::text(
            cfg.protocol,
            "user",
            &marker(row.get("summary"), row.get("covered"), row.get("logical")),
        ));
        base.extend(retained);
        base.extend_from_slice(&current[covered..]);
        changed = true;
        *body = objects::body_with(cfg.protocol, body, &base)?;
    }
    Ok(changed)
}
pub async fn recover(
    conn: &mut SqliteConnection,
    cfg: &Config,
    exec: &str,
    actor: &str,
) -> Result<Option<Value>> {
    let record=sqlx::query("SELECT j.*,p.state AS payment,p.response,p.hop FROM exec_compacts j LEFT JOIN model_attempts p ON p.logical=j.logical
       WHERE j.execution=? AND j.state='pending' ORDER BY j.rowid DESC,p.ordinal DESC LIMIT 1").bind(exec).fetch_optional(&mut *conn).await?;
    let Some(r) = record else { return Ok(None) };
    let id: String = r.try_get("id")?;
    let Some(state) = r.try_get::<Option<String>, _>("payment")? else {
        return Ok(Some(
            json!({"compact":true,"private_compact":true,"logical":r.get::<String,_>("logical"),"actor":actor,"task":null}),
        ));
    };
    let valid:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM main_turns t JOIN main_windows w ON w.conversation=t.conversation JOIN executions x ON x.id=t.execution JOIN exec_compacts j ON j.execution=x.id
      WHERE j.id=?1 AND j.generation=t.window AND j.generation=w.generation AND x.work_id IS j.work AND NOT x.cancelled
      AND j.previous IS (SELECT h.id FROM exec_compacts h WHERE h.execution=x.id AND h.state='published' ORDER BY h.rowid DESC LIMIT 1)
      AND j.source_logical=(SELECT r.id FROM model_requests r WHERE r.activation='main:'||x.id ORDER BY r.ordinal DESC LIMIT 1))")
      .bind(&id).fetch_one(&mut *conn).await?;
    let summary = if valid
        && r.get::<String, _>("profile") == cfg.contract()
        && matches!(state.as_str(), "response" | "paired")
        && !super::compact_public::history::stale(conn, exec).await?
    {
        // The summary is read as the hop that answered it.
        let answering = crate::model::chain::hop(
            cfg,
            usize::try_from(r.try_get::<Option<i64>, _>("hop")?.unwrap_or(0))?,
        )?;
        wire::summary(answering.protocol, r.try_get("response")?).ok()
    } else {
        None
    };
    sqlx::query(
        "UPDATE exec_compacts SET state=?,summary=?,diagnostic=? WHERE id=? AND state='pending'",
    )
    .bind(if summary.is_some() {
        "published"
    } else {
        "rejected"
    })
    .bind(&summary)
    .bind(
        summary
            .is_none()
            .then(|| format!("original source or private summary unavailable: {state}")),
    )
    .bind(id)
    .execute(&mut *conn)
    .await?;
    Ok(Some(json!({"compact_committed":true})))
}
/// Whose request it is, in the words of upstream's `turn_execution.py`: the Work of the turn, or none, and what the
/// turn answers. A Work that waits beside the turn is not named, so its goal is not taken for the turn's.
async fn purpose(conn: &mut SqliteConnection, exec: &str) -> Result<String> {
    let (work, goal, source): (Option<String>, Option<String>, Option<i64>) = sqlx::query_as(
        "SELECT w.id,w.goal,x.source FROM executions x LEFT JOIN work_runs r ON r.execution=x.id
         LEFT JOIN work_nodes w ON w.id=r.work AND w.goal IS NOT NULL WHERE x.id=?",
    )
    .bind(exec)
    .fetch_one(conn)
    .await?;
    let work = work.map_or_else(
        || "null".to_owned(),
        |id| {
            format!(
                r#"{{"id": {}, "goal": {}}}"#,
                json!(id),
                json!(goal.unwrap_or_default())
            )
        },
    );
    Ok(format!(
        r#"{{"current_work": {work}, "source_event_id": {}}}"#,
        json!(source)
    ))
}
/// `target` is the hop the Main request goes to: `continuation`, the one holding its provider
/// state, or the head. The body is in its protocol and must fit its limits. E's own request is
/// sent wherever its own body may go (`own`).
#[allow(clippy::too_many_arguments)]
pub async fn consider(
    conn: &mut SqliteConnection,
    cfg: &Config,
    target: &Config,
    exec: &str,
    actor: &str,
    body: &Value,
    structured: bool,
    continuation: Option<i64>,
    measure: crate::context::trigger::Measure,
) -> Result<Option<Value>> {
    let limit = input_budget(
        target.max_input_tokens,
        target.context_window,
        u64::try_from(target.max_output)?,
    );
    let tokens = wire::estimate(target, body);
    let hard = limit.is_some_and(|n| tokens > n);
    if !hard && !measure.due(cfg, tokens) {
        return Ok(None);
    }
    let fallback = || -> Result<Option<Value>> {
        if hard {
            Err("model_request_capacity".into())
        } else {
            Ok(None)
        }
    };
    if structured {
        return fallback();
    }
    let history = objects::history(conn, exec, cfg, target).await?;
    let Some(last) = history.last() else {
        return fallback();
    };
    // The activation's first request, as the body it began is held in the target's protocol.
    let (first, hop): (String, Option<i64>) = sqlx::query_as(
        "SELECT request_json,continuation FROM model_requests WHERE activation=? ORDER BY ordinal LIMIT 1",
    )
    .bind(format!("main:{exec}"))
    .fetch_one(&mut *conn)
    .await?;
    let first: Value = serde_json::from_str(&first)?;
    let built = crate::model::chain::hop(cfg, usize::try_from(hop.unwrap_or(0))?)?.protocol;
    let initial = if built == target.protocol {
        objects::parts(built, &first)?
    } else {
        match crate::model::ask::turns(built, &first) {
            Some(turns) => crate::model::ask::render(target, &turns)?,
            None => return fallback(),
        }
    };
    let previous=sqlx::query("SELECT id,covered,summary,logical,source_logical FROM exec_compacts WHERE execution=? AND state='published' ORDER BY rowid DESC LIMIT 1")
        .bind(exec).fetch_optional(&mut *conn).await?;
    let previous_marker = previous.as_ref().map(|r| {
        objects::text(
            target.protocol,
            "user",
            &marker(r.get("summary"), r.get("covered"), r.get("logical")),
        )
    });
    let focus = purpose(conn, exec).await?;
    let instruction =
        format!("{INSTRUCTION}\n本轮程序持有的目标归属（null 表示没有当前业务 Work）：{focus}");
    // What was said to this turn is source as any other once a request has carried it (upstream keeps `public_tail`,
    // the talk around the turn, and inputs still staged).
    let public:Vec<String>=sqlx::query_scalar("SELECT message FROM exec_public_tails o WHERE execution=?1 AND message IS NOT NULL
        AND NOT EXISTS(SELECT 1 FROM main_inputs i WHERE i.execution=?1 AND i.consumed AND i.event=o.last_event) ORDER BY first_event,last_event").bind(exec).fetch_all(&mut *conn).await?;
    let public: Vec<_> = public
        .iter()
        .map(|m| objects::text(target.protocol, "user", m))
        .collect();
    let chained = crate::model::chain::chained(cfg);
    let frame = if chained {
        let manifest = crate::tools::registry::pinned(conn, exec, cfg).await?;
        let mut frame = crate::model::chat::frame(None, manifest.declarations());
        frame["stream"] = json!(false);
        frame
    } else {
        Value::Null
    };
    let index = usize::try_from(continuation.unwrap_or(0))?;
    // On a chained route each candidate is admitted, by the hop it would go to, on the body that
    // hop sends; a route without fallbacks counts it against the one hop it has.
    let Some((plan, own)) = plan::select(
        target,
        body,
        &initial,
        plan::Sources {
            rounds: &history,
            public: &public,
        },
        previous_marker.as_ref(),
        &instruction,
        limit,
        if chained { None } else { limit },
        |request| own(cfg, (index, target), request, &frame),
    )?
    else {
        return fallback();
    };
    let previous = previous.as_ref().map(|r| r.get::<String, _>("id"));
    if !hard && let Some(trigger) = crate::context::trigger::watermark(cfg) {
        let mut kept = plan.base.clone();
        kept.push(objects::text(
            target.protocol,
            "user",
            &marker("", i64::try_from(plan.covered)?, ""),
        ));
        kept.extend_from_slice(&plan.retained);
        let following = objects::body_with(target.protocol, body, &kept)?;
        if wire::estimate(target, &following) >= trigger {
            return Ok(None);
        }
    }
    let stamp = hash(&json!([
        exec,
        last.logical,
        previous,
        cfg.contract(),
        plan.request
    ]));
    let exists: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM exec_compacts WHERE execution=? AND candidate=?)",
    )
    .bind(exec)
    .bind(&stamp)
    .fetch_one(&mut *conn)
    .await?;
    if exists {
        return fallback();
    }
    let (work,generation):(Option<String>,i64)=sqlx::query_as("SELECT x.work_id,t.window FROM executions x JOIN main_turns t ON t.execution=x.id WHERE x.id=?").bind(exec).fetch_one(&mut *conn).await?;
    let id = new_id(conn).await?;
    let logical = format!("private-compact:{id}");
    let activation = format!("E:{id}");
    let raw = own.body.to_string();
    let output = own.output;
    let ask = own
        .ask
        .as_ref()
        .map(|ask| crate::model::chain::keep(cfg, ask))
        .transpose()?
        .flatten();
    // The private compaction belongs to the chain it compacts; publishing it starts the next.
    let chain = attempt::main_chain(conn, exec).await?;
    execution::activate(conn, exec, &activation, &cfg.contract()).await?;
    attempt::apply(
        conn,
        &attempt::Action::Reserve(attempt::Reservation {
            activation,
            logical: logical.clone(),
            input: i64::try_from(raw.len())?,
            output,
            safe_rate_limit_once: false,
            native_tools: cfg.native_web_search,
            request: raw,
            kind: Some(attempt::RequestKind::ExecutionCompact),
            chain: Some(chain),
            task: Some(attempt::main_task(cfg)),
            continuation: own.continuation,
            ask,
        }),
    )
    .await?;
    sqlx::query("INSERT INTO exec_compacts(id,execution,work,generation,profile,source_logical,previous,candidate,covered,logical,base,selected,retained,state)
      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'pending')").bind(id).bind(exec).bind(work).bind(generation).bind(cfg.contract()).bind(&last.logical).bind(previous)
      .bind(stamp).bind(i64::try_from(plan.covered)?).bind(&logical).bind(serde_json::to_string(&plan.base)?).bind(serde_json::to_string(&plan.original)?).bind(serde_json::to_string(&plan.retained)?).execute(conn).await?;
    Ok(Some(
        json!({"compact":true,"private_compact":true,"logical":logical,"actor":actor,"task":null}),
    ))
}

/// Where a private compaction is sent, what it keeps for its fallbacks and the body its first hop
/// sends.
pub(super) struct Own {
    pub continuation: Option<i64>,
    pub ask: Option<Ask>,
    pub output: i64,
    pub body: Value,
}

/// Where E's own request goes, decided from the request itself (`request`, in the protocol of
/// `target`, the hop Main is sent to). One that still carries provider state belongs to the hop
/// holding it; any other is its own logical request, which walks the chain from the head. None
/// when the hop it goes to does not admit it.
fn own(cfg: &Config, target: (usize, &Config), request: &Value, frame: &Value) -> Option<Own> {
    use crate::model::chain;
    if !chain::chained(cfg) {
        return Some(Own {
            continuation: None,
            ask: None,
            output: target.1.max_output,
            body: request.clone(),
        });
    }
    let Some(turns) = crate::model::ask::turns(target.1.protocol, request) else {
        chain::admit(target.1, None, request).ok()?;
        return Some(Own {
            continuation: match target.0 {
                0 => None,
                hop => Some(i64::try_from(hop).ok()?),
            },
            ask: None,
            output: target.1.max_output,
            body: request.clone(),
        });
    };
    let mut layout = frame.clone();
    layout["messages"] = json!(turns);
    let ask = Ask {
        layout,
        task: None,
        native: cfg.native_web_search,
        media: vec![],
    };
    // The head sends the request as built when Main was the head's; otherwise its own body.
    let body = if target.0 == 0 {
        chain::admit(cfg, Some(&ask), request).ok()?;
        request.clone()
    } else {
        chain::first(cfg, &ask, chain::finished).ok()?.ok()?.0
    };
    Some(Own {
        continuation: None,
        ask: Some(ask),
        output: cfg.max_output,
        body,
    })
}

/// Restore a Work's own private checkpoint. Only original, completely paired
/// operations can supply an unobserved round on another activation.
pub async fn restore_work(
    conn: &mut SqliteConnection,
    exec: &str,
    work: &str,
    ctx: &mut Value,
) -> Result<()> {
    let row: Option<(String, String)> = sqlx::query_as("SELECT execution,summary FROM exec_compacts WHERE work=?1 AND execution!=?2 AND profile=(SELECT profile_contract FROM activations WHERE id='main:'||?2) AND state='published' AND summary IS NOT NULL ORDER BY rowid DESC LIMIT 1")
        .bind(work).bind(exec).fetch_optional(&mut *conn).await?;
    if let Some((original, summary)) = row {
        depend(conn, exec, &original).await?;
        ctx["execution_checkpoint"] = json!(summary);
    }
    if let Some(round) = unobserved(conn, exec, work).await? {
        ctx["unobserved_tool_round"] = round;
    }
    Ok(())
}
async fn depend(conn: &mut SqliteConnection, exec: &str, on: &str) -> Result<()> {
    sqlx::query("INSERT OR IGNORE INTO main_dependencies SELECT ?,event FROM main_dependencies WHERE execution=?")
        .bind(exec).bind(on).execute(conn).await?;
    Ok(())
}
/// The calls the Work's last answer made, with their results, while no answer has followed them (upstream
/// `WorkSession._unobserved_round`): a run that waits, or was cut off, ends on such a round.
async fn unobserved(conn: &mut SqliteConnection, exec: &str, work: &str) -> Result<Option<Value>> {
    let last: Option<(String, String, String)> = sqlx::query_as(
        "SELECT w.execution,r.id,n.profile FROM work_runs w JOIN work_nodes n ON n.id=w.work
         JOIN model_requests r ON r.activation='main:'||w.execution
         JOIN model_attempts p ON p.logical=r.id AND p.state IN('response','paired')
         WHERE w.work=? ORDER BY r.rowid DESC LIMIT 1",
    )
    .bind(work)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((earlier, logical, profile)) = last.filter(|(earlier, ..)| earlier != exec) else {
        return Ok(None);
    };
    // Whatever was withdrawn since, and a call no result was kept for, is not shown again.
    let whole: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM activations a JOIN activations b USING(profile_contract)
            WHERE a.id='main:'||?1 AND b.id='main:'||?3)
          AND EXISTS(SELECT 1 FROM model_tool_intents WHERE logical=?2)
          AND NOT EXISTS(SELECT 1 FROM model_tool_intents i JOIN operations o ON o.namespace=i.execution
            AND o.operation_id=i.operation_id WHERE i.logical=?2 AND (i.paired_receipt IS NULL
             OR o.value_source IN(SELECT source FROM invalidated_sources)))
          AND NOT EXISTS(SELECT 1 FROM executions x JOIN invalidated_sources s ON s.source=x.source WHERE x.id=?1)
          AND NOT EXISTS(SELECT 1 FROM main_dependencies d JOIN invalidated_sources s ON s.source=d.event
            WHERE d.execution=?1)",
    )
    .bind(&earlier)
    .bind(&logical)
    .bind(exec)
    .fetch_one(&mut *conn)
    .await?;
    if !whole {
        return Ok(None);
    }
    let cfg: Config = serde_json::from_str(&profile)?;
    let rounds = objects::rounds(conn, &earlier, &cfg, &cfg, Some(&logical)).await?;
    let Some(raw) = rounds
        .first()
        .and_then(|round| round.portable.first())
        .and_then(|unit| objects::user_text(cfg.protocol, unit))
    else {
        return Ok(None);
    };
    let round = serde_json::from_str(raw)?;
    depend(conn, exec, &earlier).await?;
    Ok(Some(round))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn profile(id: &str, protocol: &str, fallbacks: Vec<Value>) -> Value {
        let endpoint = if protocol == "gemini" {
            format!("http://127.0.0.1:9/v1beta/models/{id}-model:generateContent")
        } else {
            format!("http://127.0.0.1:9/{id}")
        };
        json!({"endpoint":endpoint,"model":format!("{id}-model"),"name":"Yuki",
            "merge_ms":0,"root_slots":4,"max_input_units":10000,"max_output":100,"protocol":protocol,
            "profile_binding":{"id":id,"credential_hash":id,"fallbacks":fallbacks,
                "profile":{"id":id,"provider":"fixture","capabilities":["tools"],
                    "default_max_output_tokens":100,"timeout_seconds":10.0}}})
    }

    #[test]
    fn a_compaction_without_the_state_it_compacts_walks_from_the_head() {
        let head: Config = serde_json::from_value(profile(
            "head",
            "chat",
            vec![profile("backup", "gemini", vec![])],
        ))
        .unwrap();
        let backup = crate::model::chain::carried(&head, 1).unwrap();
        let mut frame = crate::model::chat::frame(None, vec![]);
        frame["stream"] = json!(false);
        // The Main request carried the fallback's signed round; E's prefix left it out.
        let plain = json!({"contents":[{"role":"user","parts":[{"text":"earlier"}]},
            {"role":"model","parts":[{"text":"answer"}]},{"role":"user","parts":[{"text":INSTRUCTION}]}],
            "generationConfig":{"maxOutputTokens":100}});
        let walked = own(&head, (1, &backup), &plain, &frame).unwrap();
        assert_eq!(walked.continuation, None);
        assert!(walked.ask.is_some());
        // Its first hop is the head, which gets a body its own encoder built.
        assert_eq!(walked.body["model"], "head-model");
        assert!(walked.body["messages"].is_array());
        // A prefix that keeps the signed part goes to the hop that holds it, as it is.
        let mut signed = plain.clone();
        signed["contents"][1]["parts"][0]["thoughtSignature"] = json!("sig");
        let held = own(&head, (1, &backup), &signed, &frame).unwrap();
        assert_eq!(
            (held.continuation, held.ask.is_none(), held.body == signed),
            (Some(1), true, true)
        );
    }
}
