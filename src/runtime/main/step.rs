use super::Config;
use crate::{
    Result,
    context::assemble,
    model::{
        ask::Ask,
        attempt, chain,
        chat::{self, Input},
    },
    runtime::execution,
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub async fn prepare(
    conn: &mut SqliteConnection,
    cfg: &Config,
    exec: &str,
    soul: &str,
    audio: Option<&super::audio::Unheard>,
    changed: &std::collections::HashMap<String, String>,
) -> Result<Value> {
    crate::model::profile_store::runtime::pin(conn, exec, cfg).await?;
    let actor = execution::eligible(conn, exec).await?;
    let original_soul = crate::operator::domain::original_soul(conn, exec, soul).await?;
    let soul = original_soul.as_str();
    let turn=sqlx::query("SELECT t.material,t.conversation,t.window,t.rowid,t.origin,x.state FROM main_turns t JOIN executions x ON x.id=t.execution WHERE x.id=?")
        .bind(exec).fetch_one(&mut *conn).await?;
    if !matches!(
        turn.try_get::<String, _>("state")?.as_str(),
        "pending" | "running"
    ) {
        return Ok(Value::Null);
    }
    if let Some(prepared) = audio {
        let missing: Vec<i64> = sqlx::query_scalar(super::audio::MISSING)
            .bind(exec)
            .fetch_all(&mut *conn)
            .await?;
        if missing.iter().any(|id| !prepared.contains_key(id)) {
            return Ok(json!({"audio_input_changed":true}));
        }
    }
    if crate::social::model_receipt::stale(conn, exec, &actor).await? {
        return stop(conn, exec, crate::social::model_receipt::CHANGED).await;
    }
    // A Work an earlier segment limit queued continues under the same Work, root and occurrence.
    sqlx::query("UPDATE work_nodes SET status='active' WHERE status='queued' AND id IN(SELECT work FROM work_runs WHERE execution=?)")
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    sqlx::query(
        "UPDATE main_turns SET diagnostic=NULL WHERE execution=? AND diagnostic IN('segment_budget','sqlite_busy','work_activation_interrupted','activation_cancelled')",
    )
    .bind(exec)
    .execute(&mut *conn)
    .await?;
    if let Some(next) =
        crate::context::compact_public::job::recover(conn, cfg, exec, &actor).await?
    {
        return Ok(next);
    }
    if let Some(next) = crate::context::compact_exec::recover(conn, cfg, exec, &actor).await? {
        return Ok(next);
    }
    if crate::context::compact_public::history::stale(conn, exec).await? {
        return stop(conn, exec, PUBLIC_CHANGED).await;
    }
    let activation = format!("main:{exec}");
    execution::activate(conn, exec, &activation, &cfg.contract()).await?;
    let prior=sqlx::query("SELECT r.id,r.ordinal,r.request_json,p.id AS attempt,p.state,p.response,p.diagnostic,p.hop,p.usage_json,r.request_chain,r.continuation,
      coalesce(p.hop_request,r.request_json) AS sent FROM model_requests r LEFT JOIN model_attempts p ON p.logical=r.id WHERE r.activation=? ORDER BY r.ordinal DESC,p.ordinal DESC LIMIT 1")
        .bind(&activation).fetch_optional(&mut *conn).await?;
    let first = prior.is_none();
    super::observed::join(conn, exec).await?;
    let fresh: Vec<i64> = sqlx::query_scalar(
        "SELECT event FROM main_inputs WHERE execution=? AND NOT consumed ORDER BY event",
    )
    .bind(exec)
    .fetch_all(&mut *conn)
    .await?;
    let asked = !fresh.is_empty();
    let fresh = super::audio::failed(conn, fresh, audio).await?;
    if first && asked && fresh.is_empty() && crate::work::bound(conn, exec).await?.is_none() {
        sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
            .bind(exec)
            .execute(conn)
            .await?;
        return Ok(Value::Null);
    }
    let mut material = match turn.try_get::<Option<String>, _>("material")? {
        Some(raw) => serde_json::from_str::<Input>(&raw)?,
        None => Input::default(),
    };
    let zone = cfg.timezone.as_deref().unwrap_or("Asia/Shanghai");
    if !fresh.is_empty() {
        material.text = crate::context::event::trigger(conn, exec, &fresh, zone, audio).await?;
        sqlx::query("INSERT OR IGNORE INTO exec_public_tails(execution,first_event,last_event,message) VALUES(?,?,?,?)")
            .bind(exec).bind(fresh[0]).bind(fresh[fresh.len()-1]).bind(&material.text).execute(&mut *conn).await?;
    }
    let mut index = 0;
    let mut media = crate::context::request_media::Window::default();
    let mut measure = crate::context::trigger::Measure::default();
    let mut original_logical = None;
    let mut refused = None;
    let mut private = None;
    let mut observed = Vec::new();
    // The hop whose protocol the conversation is held in: the one that answered the previous
    // request, or the head for a first request.
    let mut shape = (0, cfg.clone());
    let mut body;
    if let Some(row) = prior {
        let logical: String = row.try_get("id")?;
        original_logical = Some(logical.clone());
        let state: Option<String> = row.try_get("state")?;
        if state.is_none() {
            // v63 may have reserved this request and stopped before sending it, so its stored body
            // can still offer v63's tool table. It goes out with contract 41's tools or not at all.
            if crate::tools::registry::under_v63(conn, exec).await? {
                let stored = serde_json::from_str::<Value>(row.try_get("request_json")?)
                    .ok()
                    .filter(Value::is_object);
                let Some(mut body) = stored else {
                    // The turn keeps its v63 manifest, so a later try is refused the same way.
                    return hold(conn, exec, "v63_request_not_carried").await;
                };
                let declarations = crate::tools::registry::pinned(conn, exec, cfg)
                    .await?
                    .declarations();
                retool(cfg, soul, &material, &mut body, declarations)?;
                sqlx::query("UPDATE model_requests SET request_json=? WHERE id=?")
                    .bind(body.to_string())
                    .bind(&logical)
                    .execute(&mut *conn)
                    .await?;
                crate::tools::registry::refreeze(conn, exec, cfg).await?;
            }
            crate::media::recheck(conn, cfg, exec, &logical, changed).await?;
            return Ok(json!({"logical":logical,"actor":actor,"task":material.structured}));
        }
        let ended = matches!(
            state.as_deref(),
            Some("unknown" | "response_held" | "rejected" | "dispatched")
        );
        if ended {
            let state = state.as_deref().unwrap_or_default();
            let Some(work) = crate::work::bound(conn, exec).await? else {
                return hold(conn, exec, state).await;
            };
            let due = crate::model::retry::due(conn, &logical).await?;
            // What is said meanwhile does not wait with it.
            if let Some(due) = &due
                && fresh.is_empty()
                && super::now()? < due.at
            {
                return wait_out(conn, exec, &work, due).await;
            }
            if chain::chained(cfg)
                && crate::work::failed::root(conn, &work).await?
                && let Some(due) = crate::model::retry::renewal(conn, &logical).await?
            {
                hold(conn, exec, state).await?;
                crate::work::failed::renew(
                    conn,
                    (exec, exec),
                    &work,
                    &format!("chain:{logical}"),
                    &due,
                )
                .await?;
                return Ok(Value::Null);
            }
            // With something new to say the request is made again with it, whatever became of this one.
            // A child that ended says nothing new to a request that may have been answered.
            if fresh.is_empty() && !crate::work::has_mail(conn, exec, due.is_some()).await? {
                let unread = due.is_none() && crate::model::retry::unread(conn, &logical).await?;
                if due.is_some() || unread {
                    // A Work waits out an outage; nothing was bought, so it asks again (oracle work_supervisor).
                    // Words that came with a refused request are not read yet, and are said once more.
                    let again = format!("{exec}:logical:{}", row.try_get::<i64, _>("ordinal")? + 1);
                    if crate::model::retry::reserve(conn, &logical, &again).await? {
                        crate::media::recheck(conn, cfg, exec, &again, changed).await?;
                        sqlx::query("UPDATE main_turns SET diagnostic=NULL WHERE execution=?")
                            .bind(exec)
                            .execute(conn)
                            .await?;
                        return Ok(
                            json!({"logical":again,"actor":actor,"task":material.structured}),
                        );
                    }
                }
                if due.is_none()
                    && let Some(reason) = crate::model::ended::reason(conn, &logical).await?
                {
                    return fail(conn, exec, state, reason).await;
                }
                return hold(conn, exec, state).await;
            }
            attempt::pass(conn, &logical).await?;
            refused = due.map(|_| logical.clone());
        }
        let task = material.structured.as_ref();
        index = row.try_get::<i64, _>("ordinal")? + 1;
        // The conversation continues from the bytes the answering hop was sent, in that hop's
        // protocol and with its own replay rules; a request nobody answered, from its own.
        let hop = if ended {
            row.try_get::<Option<i64>, _>("continuation")?.unwrap_or(0)
        } else {
            row.try_get("hop")?
        };
        let hop = usize::try_from(hop)?;
        let answering = chain::carried(cfg, hop)?;
        let p = answering.protocol;
        body = serde_json::from_str::<Value>(row.try_get(if ended {
            "request_json"
        } else {
            "sent"
        })?)?;
        media.remember(p, &body);
        if !ended
            && let Some(chain) = row.try_get::<Option<&str>, _>("request_chain")?
            && chain == attempt::main_chain(conn, exec).await?
        {
            measure = crate::context::trigger::Measure::prior(
                &answering,
                &body,
                row.try_get("usage_json")?,
            );
        }
        let raw = row
            .try_get::<Option<String>, _>("response")?
            .unwrap_or_default();
        let result = (!ended).then(|| answering.protocol.decode(&raw, task, &answering, &body));
        let fresh_mail = crate::work::has_mail(conn, exec, true).await?;
        let mut continue_turn = !fresh.is_empty() || fresh_mail;
        let mut batch = false;
        match result {
            None => {}
            Some(Ok(mut parsed)) => {
                let original: Value = serde_json::from_str(&raw)?;
                p.replay(
                    &mut body,
                    &crate::model::profile_store::wire::replay(&answering, &original),
                )?;
                continue_turn |= p.is_messages() && original["stop_reason"] == "pause_turn";
                if !parsed.intents.as_array().unwrap().is_empty() {
                    let tools=sqlx::query("SELECT call_id,operation_id,paired_receipt FROM model_tool_intents WHERE logical=? ORDER BY ordinal")
                        .bind(&logical).fetch_all(&mut *conn).await?;
                    if tools.iter().any(|t| {
                        t.try_get::<Option<String>, _>("paired_receipt")
                            .ok()
                            .flatten()
                            .is_none()
                    }) {
                        // What a session asked for is not done once another has begun.
                        if left(conn, exec).await? {
                            return hold(conn, exec, "window_reset").await;
                        }
                        let admitted = admit(conn, cfg, exec, &actor, &logical).await?;
                        return Ok(json!({"pair":logical,"actor":actor,"admitted":admitted}));
                    }
                    for t in &tools {
                        p.output(
                            &mut body,
                            t.try_get("call_id")?,
                            crate::host::selected_processor::receipt(
                                conn,
                                exec,
                                t.try_get("operation_id")?,
                                t.try_get("paired_receipt")?,
                            )
                            .await?
                            .as_ref(),
                        )?;
                    }
                    for t in tools {
                        media.fresh.insert(crate::context::request_media::identity(
                            t.try_get("call_id")?,
                            t.try_get("operation_id")?,
                        ));
                        crate::media::append_image(
                            conn,
                            &answering,
                            exec,
                            t.try_get("operation_id")?,
                            t.try_get("call_id")?,
                            &mut body,
                        )
                        .await?;
                    }
                    if fresh.is_empty() && crate::work::pause(conn, exec, &logical).await? {
                        return Ok(Value::Null);
                    }
                    if !fresh.is_empty() {
                        // What was said while it chose to wait is read first, and it may wait again.
                        crate::work::wait::forgo(conn, exec, &logical).await?;
                    } else if crate::work::wait::settle(conn, exec, &logical).await? {
                        return Ok(Value::Null);
                    }
                    if !continue_turn && crate::work::settle(conn, exec, &logical, None).await? {
                        return Ok(Value::Null);
                    }
                    continue_turn = true;
                    batch = true;
                }
                if !continue_turn {
                    // A search is no answer, and nothing says that asking again would not repeat it.
                    if task.is_none()
                        && ["content", "text"].iter().all(|field| {
                            parsed.result[*field]
                                .as_str()
                                .is_none_or(|text| text.trim().is_empty())
                        })
                        && !crate::model::answered::searches(&raw).is_empty()
                    {
                        return fail(
                            conn,
                            exec,
                            "native_search_unanswered",
                            crate::model::ended::NATIVE,
                        )
                        .await;
                    }
                    if task.is_none() {
                        super::self_report::retain(
                            conn,
                            exec,
                            &logical,
                            row.try_get("attempt")?,
                            &mut parsed.result,
                        )
                        .await?;
                        // What a worker ends with is its result, and is kept whole (upstream bounds it in `ChatService` only).
                        if let Some(most) = crate::settings::get().limits.output_characters
                            && !child(conn, exec).await?
                        {
                            for field in ["content", "text"] {
                                if let Some(text) = parsed.result[field].as_str()
                                    && text.chars().count() > most
                                {
                                    let kept: String = text.chars().take(most).collect();
                                    parsed.result[field] = json!(kept);
                                }
                            }
                        }
                    }
                    if crate::work::settle(conn, exec, &logical, Some(&parsed.result)).await? {
                        return Ok(Value::Null);
                    }
                    sqlx::query("UPDATE main_turns SET result=? WHERE execution=?")
                        .bind(parsed.result.to_string())
                        .bind(exec)
                        .execute(&mut *conn)
                        .await?;
                    sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
                        .bind(exec)
                        .execute(conn)
                        .await?;
                    return Ok(Value::Null);
                }
            }
            Some(Err(err)) => {
                if task.is_none_or(|task| index > i64::from(task.validation_retries)) {
                    return fail(
                        conn,
                        exec,
                        "validation_failed",
                        crate::model::ended::INVALID,
                    )
                    .await;
                }
                p.user(&mut body, &format!("Correct the structured result: {err}"))?;
            }
        }
        if batch && super::observed::give_way(conn, exec).await? {
            return Ok(Value::Null);
        }
        if crate::work::bound(conn, exec).await?.is_some() {
            // Always check the Work lease. Host admission owns the effects and compaction,
            // but leaves Main's initial activation intact (turn_execution._finalize_initial_layout).
            let mut state = crate::work::context(conn, exec).await?;
            let ordinary = state["kind"] == "accept"
                && state["goal"] == ""
                && sqlx::query_scalar::<_, bool>(
                    "SELECT EXISTS(SELECT 1 FROM work_accept_sources WHERE work=? AND admission='host')",
                )
                .bind(state["work_id"].as_str())
                .fetch_one(&mut *conn)
                .await?;
            let (inbox, last) = crate::work::private_input(conn, exec).await?;
            private = last;
            if !ordinary || !inbox.is_empty() {
                if ordinary {
                    state = json!({"state":"no_active_work","state_scope":"current_activation"});
                }
                if !inbox.is_empty() {
                    state["private_inbox"] = json!(inbox);
                }
                p.user(
                    &mut body,
                    &format!("\n\n<runtime_context>\n{state}\n</runtime_context>\n\n"),
                )?;
            }
        }
        observed = super::observed::read(conn, exec, zone).await?;
        for line in
            super::observed::merged(conn, exec, &material.text, &fresh, &observed, zone, audio)
                .await?
        {
            p.user(&mut body, &line)?;
        }
        shape = (hop, answering);
    } else {
        let history = crate::context::compact_public::history::prepare(
            conn,
            exec,
            &actor,
            &assemble::static_program(cfg, soul),
            zone,
        )
        .await?;
        let mut origin_kind = None;
        if let Some(origin) = turn.try_get::<Option<String>, _>("origin")? {
            let kind: String = sqlx::query_scalar("SELECT kind FROM main_origins WHERE ref=?")
                .bind(&origin)
                .fetch_one(&mut *conn)
                .await?;
            // A plugin's notice says itself what it is.
            if !origin.starts_with("notification:") {
                material
                    .context
                    .insert(0, json!({"source_kind":kind,"source_ref":origin}));
            }
            origin_kind = Some(kind);
        }
        let mut work = crate::work::context(conn, exec).await?;
        let (inbox, last) = crate::work::private_input(conn, exec).await?;
        private = last;
        if !inbox.is_empty() {
            work["private_inbox"] = json!(inbox);
        }
        if let Some(first) = crate::work::original_request(conn, exec).await? {
            work["original_request"] = first;
        }
        let unobserved = work["unobserved_tool_round"].clone();
        material.context.push(work);
        // Child agents, plugin and extraction turns carry no layers. A layer that fails to render
        // costs this turn that layer, an audience that cannot be resolved both, never the turn.
        let layers = match origin_kind.as_deref() {
            Some("plugin" | "child" | "memory_extract") => Default::default(),
            _ => {
                let conversation: String = turn.try_get("conversation")?;
                let layers = crate::memory::layers::turn(conn, exec, &conversation, zone)
                    .await
                    .unwrap_or_else(|e| {
                        eprintln!("memory_layers_render_failed: {e}");
                        Default::default()
                    });
                crate::skills::directory::lead(conn, &conversation, layers).await
            }
        };
        let manifest = crate::tools::registry::pinned(conn, exec, cfg).await?;
        let slots =
            crate::tools::transient::live(conn, exec, crate::tools::transient::now()?).await?;
        if !slots.is_empty() {
            // The occupied slots as they read, without how they are stored (upstream `project_short_state`).
            let shown: Vec<Value> = slots
                .iter()
                .map(|slot| json!({"slot":slot["slot"],"text":slot["text"]}))
                .collect();
            material.context.push(json!({"short_state":shown}));
        }
        if let Some(hint) = super::reply_hint::material(conn, exec, origin_kind.as_deref()).await? {
            material.context.push(hint);
        }
        let layout = assemble::body(
            cfg,
            soul,
            &layers,
            &material,
            history,
            manifest.declarations(),
        );
        body = cfg
            .protocol
            .request(layout, cfg, material.structured.as_ref())?;
        media.fresh.extend(
            crate::media::append_unobserved(conn, cfg, exec, &unobserved, &mut body).await?,
        );
    }
    if original_logical.is_some() && crate::tools::registry::under_v63(conn, exec).await? {
        // A turn paid under v63 goes on under contract 41: its old tool table is never offered
        // again, and its history stays as it was paid. The turn keeps its v63 manifest until this
        // body is reserved, so a step that returns first, such as a compaction, comes back here.
        let declarations = crate::tools::registry::pinned(conn, exec, cfg)
            .await?
            .declarations();
        retool(cfg, soul, &material, &mut body, declarations)?;
    }
    let task = material.structured.clone();
    let structured = task.is_some();
    // Where the request goes is decided from its final body, after E and P are applied: one
    // that still carries a hop's provider state goes to that hop, checked against that hop's
    // limits; any other walks its chain from the head, built for each hop from the logical
    // request (oracle executor).
    let (continuation, main) = loop {
        let (hop, target) = (shape.0, &shape.1);
        if target.protocol.is_messages() {
            crate::model::messages::cache_last(&mut body)?;
        }
        if let Some(logical) = original_logical.as_deref() {
            crate::context::compact_exec::adopt(conn, target, exec, logical, &mut body).await?;
        }
        loop {
            crate::media::withhold(conn, exec, target.protocol, &mut body, changed).await?;
            if !media.carry(target, &mut body)? {
                return hold(conn, exec, "media_request_budget_exceeded").await;
            }
            match crate::context::compact_public::job::consider(
                conn, cfg, target, exec, &actor, &mut body, structured, measure,
            )
            .await
            {
                Ok(Some(next)) => return Ok(next),
                Ok(None) => {}
                Err(e) if e.to_string() == "model_request_capacity" => {}
                Err(e) => return Err(e),
            }
            // A stored E may have been purchased after P changed the initial native
            // prefix. Reapply it to that exact prefix, then check if retiring the
            // private chain made another original public route legal.
            if let Some(logical) = original_logical.as_deref()
                && crate::context::compact_exec::adopt(conn, target, exec, logical, &mut body)
                    .await?
            {
                continue;
            }
            break;
        }
        crate::media::withhold(conn, exec, target.protocol, &mut body, changed).await?;
        if !media.carry(target, &mut body)? {
            return hold(conn, exec, "media_request_budget_exceeded").await;
        }
        let Some(mut turns) = crate::model::ask::turns(target.protocol, &body) else {
            break ((hop > 0).then_some(hop), None);
        };
        if !chain::chained(cfg) {
            break (None, None);
        }
        crate::context::request_media::mark(
            &mut turns,
            &crate::media::tools::made(conn, exec).await?,
        );
        let manifest = crate::tools::registry::pinned(conn, exec, cfg).await?;
        let mut layout = chat::frame(task.as_ref(), manifest.declarations());
        layout["stream"] = json!(false);
        layout["messages"] = json!(turns);
        let ask = Ask {
            layout,
            task: task.clone(),
            // A structured request never carries native tools (responses::request).
            native: cfg.native_web_search && task.is_none(),
            media: vec![],
        };
        if hop == 0 {
            break (None, Some(ask));
        }
        // The conversation a fallback answered moves back to the head; if the head cannot
        // carry it, it stays where it is.
        match ask.rebuild(cfg) {
            Some(rebuilt) => {
                body = rebuilt;
                shape = (0, cfg.clone());
            }
            None => break (Some(hop), None),
        }
    };
    let target = &shape.1;
    let continuation = continuation.map(i64::try_from).transpose()?;
    // The hop Main is sent to admits it by the rule every hop passes. A body it cannot hold is
    // E's to compact, or held below when it cannot.
    if chain::chained(cfg)
        && let Err(chain::Refusal::Capability) = chain::admit(target, main.as_ref(), &body)
    {
        let diagnostic = chain::Refusal::Capability.diagnostic();
        return fail(conn, exec, diagnostic, crate::model::ended::UNSUPPORTED).await;
    }
    match crate::context::compact_exec::consider(
        conn,
        cfg,
        target,
        exec,
        &actor,
        &body,
        structured,
        continuation,
        measure,
    )
    .await
    {
        Ok(Some(next)) => return Ok(next),
        Ok(None) => {}
        Err(e) if e.to_string() == "model_request_capacity" => {
            return hold(conn, exec, "model_request_capacity").await;
        }
        Err(e) => return Err(e),
    }
    let output = target.max_output;
    let ask = main
        .as_ref()
        .map(|ask| chain::keep(cfg, ask))
        .transpose()?
        .flatten();
    let raw = body.to_string();
    let logical = format!("{exec}:logical:{index}");
    let estimated = i64::try_from(raw.len())?;
    let request_chain = attempt::main_chain(conn, exec).await?;
    attempt::apply(
        conn,
        &attempt::Action::Reserve(attempt::Reservation {
            activation,
            logical: logical.clone(),
            input: estimated,
            output,
            safe_rate_limit_once: false,
            native_tools: chain::native_tools(&body),
            request: raw,
            kind: Some(attempt::RequestKind::Main),
            chain: Some(request_chain),
            task: Some(attempt::main_task(cfg)),
            continuation,
            ask,
        }),
    )
    .await?;
    if let Some(refused) = refused {
        // Said again with more, it is still that request: another refusal makes the next wait longer.
        sqlx::query("UPDATE model_requests SET retry_of=? WHERE id=?")
            .bind(refused)
            .bind(&logical)
            .execute(&mut *conn)
            .await?;
        sqlx::query("UPDATE main_turns SET diagnostic=NULL WHERE execution=?")
            .bind(exec)
            .execute(&mut *conn)
            .await?;
    }
    crate::tools::registry::refreeze(conn, exec, cfg).await?;
    if let Some(last) = private {
        crate::work::private_sent(conn, exec, &logical, last).await?;
    }
    if first {
        super::observed::woken(conn, exec).await?;
    }
    super::observed::sent(conn, exec, &observed).await?;
    sqlx::query("UPDATE main_inputs SET asked=?,consumed=1 WHERE execution=? AND NOT consumed")
        .bind(&logical)
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE main_turns SET busy=0 WHERE execution=? AND busy<>0")
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE executions SET state='running' WHERE id=?")
        .bind(exec)
        .execute(conn)
        .await?;
    Ok(json!({"logical":logical,"actor":actor,"task":material.structured}))
}

/// Gives a body built under v63 contract 41's tool table, `tool_choice` and `toolConfig` from a
/// fresh body, and leaves the rest of it as it was paid.
fn retool(
    cfg: &Config,
    soul: &str,
    material: &Input,
    body: &mut Value,
    declarations: Vec<Value>,
) -> Result<()> {
    let layout = assemble::body(
        cfg,
        soul,
        "",
        &Input {
            structured: material.structured.clone(),
            ..Input::default()
        },
        Vec::new(),
        declarations,
    );
    let fresh = cfg
        .protocol
        .request(layout, cfg, material.structured.as_ref())?;
    let body = body
        .as_object_mut()
        .ok_or("paid request is not an object")?;
    for key in ["tools", "tool_choice", "toolConfig"] {
        match fresh.get(key) {
            Some(value) => body.insert(key.into(), value.clone()),
            None => body.remove(key),
        };
    }
    Ok(())
}

/// Whether the turn is a worker's.
async fn child(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM work_runs r JOIN work_nodes w ON w.id=r.work WHERE r.execution=? AND w.parent IS NOT NULL)",
    )
    .bind(exec)
    .fetch_one(conn)
    .await?)
}

/// Whether an ordinary turn belongs to a session that is over. Work ends by its own state.
async fn left(conn: &mut SqliteConnection, exec: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM main_turns t JOIN executions x ON x.id=t.execution JOIN main_windows w ON w.conversation=t.conversation
         WHERE t.execution=? AND x.work_id IS NULL AND x.origin IS NULL AND w.generation<>t.window)",
    )
    .bind(exec)
    .fetch_one(conn)
    .await?)
}

/// Whether the Host admits this request into a Work before the batch is paired: its first batch
/// holding a call that is neither send nor a Work control, unless the model starts a Work in it.
/// In a group only what was said to the Bot is admitted (upstream `admit_business_segment`);
/// children, Work runs and automation never are.
async fn admit(
    conn: &mut SqliteConnection,
    cfg: &Config,
    exec: &str,
    actor: &str,
    logical: &str,
) -> Result<bool> {
    if crate::work::bound(conn, exec).await?.is_some() {
        return Ok(false);
    }
    let said: Option<(i64, bool, String)> = sqlx::query_as("SELECT x.source,d.scope='private',e.envelope FROM executions x JOIN events e ON e.id=x.source JOIN entries d ON d.id=e.entry_id WHERE x.id=? AND x.origin IS NULL AND x.work_id IS NULL")
        .bind(exec)
        .fetch_optional(&mut *conn)
        .await?;
    let Some((event, private, envelope)) = said else {
        return Ok(false);
    };
    if !private && !crate::ingress::addressed::stored(conn, &envelope).await? {
        return Ok(false);
    }
    let calls: Vec<(String, String)> = sqlx::query_as("SELECT CASE WHEN o.action='external' THEN o.target ELSE o.action END,o.payload FROM model_tool_intents i JOIN operations o ON o.namespace=i.execution AND o.operation_id=i.operation_id WHERE i.logical=? AND i.paired_receipt IS NULL")
        .bind(logical)
        .fetch_all(&mut *conn)
        .await?;
    const WORK_CONTROL: [&str; 5] = [
        "get_tasks",
        "manage_task",
        "wait",
        "start_subtask",
        "message_task",
    ];
    let own = calls.iter().any(|(name, payload)| {
        name == "manage_task"
            && serde_json::from_str::<Value>(payload).is_ok_and(|p| p["action"] == "start")
    });
    let effect = calls
        .iter()
        .any(|(name, _)| name != "send" && !WORK_CONTROL.contains(&name.as_str()));
    if own || !effect {
        return Ok(false);
    }
    crate::work::admit(conn, cfg, exec, actor, event).await?;
    Ok(true)
}
/// Leaves a Work queued until `due`: its turn comes back by itself then.
async fn wait_out(
    conn: &mut SqliteConnection,
    exec: &str,
    work: &str,
    due: &crate::model::retry::Due,
) -> Result<Value> {
    sqlx::query("UPDATE work_nodes SET status='queued' WHERE id=? AND status='active'")
        .bind(work)
        .execute(&mut *conn)
        .await?;
    sqlx::query(
        "UPDATE main_turns SET ready_after=max(ready_after,?),diagnostic=? WHERE execution=?",
    )
    .bind(due.at)
    .bind(due.reason)
    .bind(exec)
    .execute(conn)
    .await?;
    Ok(Value::Null)
}

/// Holds a turn whose model request ended for good; its Work, if it has one, has failed for `reason`.
async fn fail(
    conn: &mut SqliteConnection,
    exec: &str,
    diagnostic: &str,
    reason: &str,
) -> Result<Value> {
    hold(conn, exec, diagnostic).await?;
    crate::work::failed::fail(conn, exec, reason).await?;
    Ok(Value::Null)
}

const PUBLIC_CHANGED: &str = "public_source_changed";

/// Holds a turn that something other than its model request stopped. Its Work, if it has one, then ends as the
/// oracle ends it (`activation_outcome`): with a changed or erased source it goes on by itself in a new run, a busy
/// database is tried again, and an error of the program or a profile that cannot be used fails it. A run whose Work
/// is paused stays as it is, for the resume. A turn without a Work stays held.
pub(super) async fn stop(
    conn: &mut SqliteConnection,
    exec: &str,
    diagnostic: &str,
) -> Result<Value> {
    use crate::work::failed;
    let stands = failed::stands(conn, exec).await?;
    let ends = matches!(
        diagnostic,
        PUBLIC_CHANGED
            | crate::social::model_receipt::CHANGED
            | "runner_failed"
            | "runner_interrupted"
            | "original_profile_unavailable"
            | failed::BUSY
    );
    if stands && ends && failed::paused(conn, exec).await? {
        return Ok(Value::Null);
    }
    if stands && diagnostic == failed::BUSY {
        failed::busy(conn, exec).await?;
        return Ok(Value::Null);
    }
    hold(conn, exec, diagnostic).await?;
    if stands {
        match diagnostic {
            PUBLIC_CHANGED | crate::social::model_receipt::CHANGED => {
                failed::stopped(conn, exec, diagnostic, true).await?;
            }
            "runner_failed" | "runner_interrupted" => {
                failed::stopped(conn, exec, diagnostic, false).await?;
            }
            "original_profile_unavailable" => {
                failed::fail(conn, exec, crate::model::ended::UNCONFIGURED).await?;
            }
            _ => {}
        }
    }
    Ok(Value::Null)
}

pub async fn hold(conn: &mut SqliteConnection, exec: &str, diagnostic: &str) -> Result<Value> {
    let stopped = sqlx::query(
        "UPDATE executions SET state='held' WHERE id=? AND state IN ('pending','running')",
    )
    .bind(exec)
    .execute(&mut *conn)
    .await?;
    if stopped.rows_affected() == 1 {
        crate::work::management::stopped(conn, exec).await?;
    }
    sqlx::query("UPDATE main_turns SET diagnostic=? WHERE execution=? AND EXISTS(SELECT 1 FROM executions x WHERE x.id=? AND x.state='held')")
        .bind(diagnostic).bind(exec).bind(exec).execute(conn).await?;
    Ok(Value::Null)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The turn of message 3 was answered with a call that has not been carried out.
    const ANSWERED: &str = r#"UPDATE executions SET state='running' WHERE id='turn-3';
     INSERT INTO main_windows(conversation,generation) VALUES('private',1);
     INSERT INTO main_turns(execution,conversation,window,ready_after) VALUES('turn-3','private',1,0);
     INSERT INTO root_budgets(root,max_requests,max_units) VALUES('turn-3',4,100000);
     INSERT INTO budget_members(execution,root) VALUES('turn-3','turn-3');
     INSERT INTO model_requests(id,activation,ordinal,root,estimated_input,max_output,retry_unbilled,native_tools,request_json)
      VALUES('request','main:turn-3',0,'turn-3',1,128,0,0,
       '{"messages":[],"tools":[{"type":"function","function":{"name":"send","parameters":{"type":"object"}}}]}');
     INSERT INTO model_attempts(id,logical,ordinal,state,response) VALUES('attempt','request',0,'response',
      '{"choices":[{"finish_reason":"tool_calls","message":{"role":"assistant","content":null,"tool_calls":[
        {"id":"call","type":"function","function":{"name":"send","arguments":"{\"text\":\"late\"}"}}]}}]}');
     INSERT INTO operations(namespace,operation_id,action,target,payload,state) VALUES('turn-3','send-1','external','send','{"text":"late"}','intent');
     INSERT INTO model_tool_intents(logical,ordinal,call_id,execution,operation_id) VALUES('request',0,'call','turn-3','send-1');"#;

    #[tokio::test]
    async fn a_private_instruction_is_read_with_the_request_that_carries_it() {
        crate::commands::tests::opened("private-inbox", async |db| {
            sqlx::raw_sql(ANSWERED).execute(&mut *db).await?;
            // It answered in words, and an instruction came for its Work. The request that follows is too large.
            sqlx::raw_sql(r#"DELETE FROM model_tool_intents; DELETE FROM operations WHERE namespace='turn-3';
                 UPDATE model_attempts SET response='{"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"done"}}]}';
                 UPDATE model_requests SET request_json=json_object('messages',json_array(json_object('role','user','content',printf('%.400000c','x'))));
                 UPDATE executions SET work_id='work-3' WHERE id='turn-3';
                 INSERT INTO work_runs(execution,work,occurrence,kind) VALUES('turn-3','work-3','3','start');
                 INSERT INTO work_mail(work,origin_execution,source_key,kind,body) VALUES('work-3','turn-1','told','instruction','use the blue one');"#)
                .execute(&mut *db)
                .await?;
            let cfg: Config = serde_json::from_value(json!({"endpoint":"http://127.0.0.1:9/v1/chat/completions",
                "model":"fixture","name":"Yuki","merge_ms":0,"root_slots":4,"max_input_units":100000,"max_output":128,
                "max_input_tokens":20000}))?;
            const READ: &str = "SELECT count(*) FROM work_consumption WHERE work='work-3' AND watermark=(SELECT max(id) FROM work_mail)";
            assert_eq!(prepare(db, &cfg, "turn-3", "", None, &Default::default()).await?, Value::Null);
            assert_eq!(sqlx::query_scalar::<_, i64>(READ).fetch_one(&mut *db).await?, 0);
            // Once it fits, the instruction is still in it.
            sqlx::raw_sql(r#"UPDATE model_requests SET request_json='{"messages":[{"role":"user","content":"x"}]}';
                 UPDATE executions SET state='running' WHERE id='turn-3';"#)
                .execute(&mut *db)
                .await?;
            let step = prepare(db, &cfg, "turn-3", "", None, &Default::default()).await?;
            let sent: String = sqlx::query_scalar("SELECT request_json FROM model_requests WHERE id=?")
                .bind(step["logical"].as_str())
                .fetch_one(&mut *db)
                .await?;
            assert!(sent.contains("private_inbox") && sent.contains("use the blue one"), "{sent}");
            assert_eq!(sqlx::query_scalar::<_, i64>(READ).fetch_one(&mut *db).await?, 1);
            Ok(())
        })
        .await;
    }

    #[tokio::test]
    async fn a_lost_request_is_followed_by_another_only_for_something_new() {
        crate::commands::tests::opened("lost-request", async |db| {
            sqlx::raw_sql(ANSWERED).execute(&mut *db).await?;
            // The answer was lost, and a child ended by itself meanwhile.
            sqlx::raw_sql(r#"DELETE FROM model_tool_intents; DELETE FROM operations WHERE namespace='turn-3';
                 UPDATE model_attempts SET state='unknown',ever_unknown=1,response=NULL;
                 UPDATE model_requests SET request_json='{"messages":[{"role":"user","content":"x"}]}';
                 UPDATE executions SET work_id='work-3' WHERE id='turn-3';
                 UPDATE work_nodes SET parent='work-3',status='completed' WHERE id='work-1';
                 INSERT INTO work_runs(execution,work,occurrence,kind) VALUES('turn-3','work-3','3','start'),('worker','work-1','1','child');
                 INSERT INTO work_mail(work,origin_execution,source_key,kind,body) VALUES('work-3','worker','ended','child_terminal','done');"#)
                .execute(&mut *db)
                .await?;
            let cfg: Config = serde_json::from_value(json!({"endpoint":"http://127.0.0.1:9/v1/chat/completions",
                "model":"fixture","name":"Yuki","merge_ms":0,"root_slots":4,"max_input_units":100000,"max_output":128}))?;
            const SEEN: &str = "SELECT w.status,x.state,(SELECT count(*) FROM model_requests) FROM work_nodes w JOIN executions x ON x.id='turn-3' WHERE w.id='work-3'";
            assert!(crate::work::has_mail(db, "turn-3", true).await?);
            assert_eq!(prepare(db, &cfg, "turn-3", "", None, &Default::default()).await?, Value::Null);
            let seen: (String, String, i64) = sqlx::query_as(SEEN).fetch_one(&mut *db).await?;
            assert_eq!(seen, ("failed".to_owned(), "held".to_owned(), 1));
            sqlx::raw_sql("INSERT INTO work_mail(work,origin_execution,source_key,kind,body) VALUES('work-3','turn-1','told','operator_control','go on');
                 UPDATE work_nodes SET status='active' WHERE id='work-3'; UPDATE executions SET state='pending' WHERE id='turn-3';")
                .execute(&mut *db)
                .await?;
            let step = prepare(db, &cfg, "turn-3", "", None, &Default::default()).await?;
            assert_eq!(step["logical"], "turn-3:logical:1");
            let rows: Vec<(bool, Option<i64>)> =
                sqlx::query_as("SELECT passed,mail_before FROM model_requests ORDER BY ordinal")
                    .fetch_all(&mut *db)
                    .await?;
            assert_eq!(rows, [(true, None), (false, Some(0))]);
            // Refused for good, the request gives its instruction to the run that goes on after it.
            sqlx::raw_sql("INSERT INTO model_attempts(id,logical,ordinal,state,refusal,not_accepted) VALUES('second','turn-3:logical:1',0,'rejected','invalid_request',1);
                 INSERT INTO main_inputs(event,execution,consumed,asked) VALUES(1,'turn-3',1,'turn-3:logical:1'),(3,'turn-3',1,'request');
                 UPDATE executions SET state='held' WHERE id='turn-3';")
                .execute(&mut *db)
                .await?;
            assert!(crate::model::retry::unread(db, "turn-3:logical:1").await?);
            crate::work::tree::unread(db, "work-3", "due").await?;
            let words: Vec<(i64, String, bool)> =
                sqlx::query_as("SELECT event,execution,consumed FROM main_inputs ORDER BY event")
                    .fetch_all(&mut *db)
                    .await?;
            assert_eq!(words, [(1, "due".to_owned(), false), (3, "turn-3".to_owned(), true)]);
            let mark: i64 = sqlx::query_scalar("SELECT watermark FROM work_consumption WHERE work='work-3'")
                .fetch_one(&mut *db)
                .await?;
            assert_eq!(mark, 0);
            Ok(())
        })
        .await;
    }

    #[tokio::test]
    async fn an_error_leaves_a_paused_run_and_a_busy_database_is_waited_for() {
        crate::commands::tests::opened("stopped-run", async |db| {
            sqlx::raw_sql(ANSWERED).execute(&mut *db).await?;
            // The worker of a paused Work.
            sqlx::raw_sql(
                "UPDATE executions SET work_id='work-3' WHERE id='turn-3';
                 INSERT INTO work_runs(execution,work,occurrence,kind) VALUES('turn-3','work-3','3','child');
                 UPDATE work_nodes SET parent='work-1' WHERE id='work-3';
                 INSERT INTO work_suspensions(work,reason) VALUES('work-1','operator_paused');",
            )
            .execute(&mut *db)
            .await?;
            const SEEN: &str = "SELECT x.state,w.status,t.diagnostic FROM executions x JOIN work_nodes w ON w.id=x.work_id JOIN main_turns t ON t.execution=x.id WHERE x.id='turn-3'";
            type Seen = (String, String, Option<String>);
            for error in ["runner_failed", crate::social::model_receipt::CHANGED, "sqlite_busy"] {
                stop(db, "turn-3", error).await?;
                let seen: Seen = sqlx::query_as(SEEN).fetch_one(&mut *db).await?;
                assert_eq!(seen, ("running".to_owned(), "active".to_owned(), None), "{error}");
            }
            sqlx::query("DELETE FROM work_suspensions").execute(&mut *db).await?;
            for wait in [250, 750, 1500, 1500] {
                sqlx::query("UPDATE main_turns SET ready_after=0 WHERE execution='turn-3'")
                    .execute(&mut *db)
                    .await?;
                let before = crate::runtime::main::now()?;
                stop(db, "turn-3", "sqlite_busy").await?;
                let after = crate::runtime::main::now()?;
                let due: i64 = sqlx::query_scalar("SELECT ready_after FROM main_turns WHERE execution='turn-3'")
                    .fetch_one(&mut *db)
                    .await?;
                assert!((before + wait..=after + wait).contains(&due), "{wait}");
            }
            let seen: Seen = sqlx::query_as(SEEN).fetch_one(&mut *db).await?;
            assert_eq!(seen, ("running".to_owned(), "queued".to_owned(), Some("sqlite_busy".to_owned())));
            stop(db, "turn-3", "runner_failed").await?;
            let seen: Seen = sqlx::query_as(SEEN).fetch_one(&mut *db).await?;
            assert_eq!(seen, ("held".to_owned(), "failed".to_owned(), Some("runner_failed".to_owned())));
            Ok(())
        })
        .await;
    }

    /// T3728 with checkpoint_failure: the answer that ended a native turn is stored, and the write after it finds the
    /// database busy. The turn goes on from the stored answer, and nothing is asked again.
    #[tokio::test]
    async fn a_failed_write_after_a_native_answer_buys_no_second_one() {
        let tail = json!({"type":"reasoning","id":"tail","summary":[],"encrypted_content":"kept"});
        let search = json!({"type":"web_search_call","id":"search","status":"in_progress",
            "action":{"type":"search","query":"not confirmed"}});
        for (name, output, attempt, turn) in [
            ("native-tail", json!([tail]), "response", "completed"),
            (
                "native-open",
                json!([tail, search]),
                "response_held",
                "held",
            ),
        ] {
            crate::commands::tests::opened(name, async |db| {
                sqlx::raw_sql(ANSWERED).execute(&mut *db).await?;
                sqlx::raw_sql(r#"DELETE FROM model_tool_intents; DELETE FROM operations WHERE namespace='turn-3';
                     UPDATE model_requests SET native_tools=1,request_json='{"model":"fixture","input":[],"tools":[{"type":"web_search"}]}';
                     UPDATE executions SET work_id='work-3' WHERE id='turn-3';
                     INSERT INTO work_runs(execution,work,occurrence,kind) VALUES('turn-3','work-3','3','start');"#)
                    .execute(&mut *db)
                    .await?;
                sqlx::query("UPDATE model_attempts SET state=?,response=?")
                    .bind(attempt)
                    .bind(json!({"id":"answer","status":"completed","output":output}).to_string())
                    .execute(&mut *db)
                    .await?;
                let cfg: Config = serde_json::from_value(json!({"protocol":"openai_responses","native_web_search":true,
                    "endpoint":"http://127.0.0.1:9/v1/responses","model":"fixture","name":"Yuki","merge_ms":0,
                    "root_slots":4,"max_input_units":100000,"max_output":128}))?;
                stop(db, "turn-3", "sqlite_busy").await?;
                assert_eq!(prepare(db, &cfg, "turn-3", "", None, &Default::default()).await?, Value::Null);
                let seen: (String, i64, i64) = sqlx::query_as(
                    "SELECT state,(SELECT count(*) FROM model_requests),(SELECT count(*) FROM model_attempts) FROM executions WHERE id='turn-3'",
                )
                .fetch_one(&mut *db)
                .await?;
                assert_eq!(seen, (turn.to_owned(), 1, 1), "{name}");
                Ok(())
            })
            .await;
        }
    }

    #[tokio::test]
    async fn no_call_is_carried_out_for_a_turn_whose_session_is_over() {
        crate::commands::tests::opened("window-gone", async |db| {
            sqlx::raw_sql(ANSWERED).execute(&mut *db).await?;
            let cfg: Config = serde_json::from_value(json!({"endpoint":"http://127.0.0.1:9/v1/chat/completions",
                "model":"fixture","name":"Yuki","merge_ms":0,"root_slots":4,"max_input_units":100000,"max_output":128}))?;
            let step = prepare(db, &cfg, "turn-3", "", None, &Default::default()).await?;
            assert_eq!(step["pair"], "request");
            sqlx::query("UPDATE main_windows SET generation=2")
                .execute(&mut *db)
                .await?;
            assert_eq!(prepare(db, &cfg, "turn-3", "", None, &Default::default()).await?, Value::Null);
            let turn: (String, String) = sqlx::query_as(
                "SELECT x.state,t.diagnostic FROM executions x JOIN main_turns t ON t.execution=x.id WHERE x.id='turn-3'",
            )
            .fetch_one(&mut *db)
            .await?;
            assert_eq!(turn, ("held".to_owned(), "window_reset".to_owned()));
            Ok(())
        })
        .await;
    }
}
