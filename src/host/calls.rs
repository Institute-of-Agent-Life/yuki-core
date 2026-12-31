use super::{domain, grants};
use crate::{Result, identity::new_id, privacy::source, runtime::effects};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

#[derive(Clone)]
pub struct Request {
    pub vision: bool,
    pub plugin: String,
    pub revision: String,
    pub execution: String,
    pub operation: String,
    pub method: String,
    pub name: String,
    pub args: Value,
    pub parent: Option<String>,
    pub ordinal: Option<i64>,
}
pub enum Change {
    Open(Request),
    Dispatch {
        handle: String,
        plugin: String,
        generation: String,
    },
    Settle {
        handle: String,
        plugin: String,
        generation: String,
        body: Value,
        error: bool,
    },
    Unsent {
        handle: String,
        generation: String,
    },
}
async fn actor(conn: &mut SqliteConnection, exec: &str) -> Result<String> {
    Ok(
        sqlx::query_scalar("SELECT coalesce(original_actor,origin) FROM executions WHERE id=?")
            .bind(exec)
            .fetch_one(conn)
            .await?,
    )
}
/// Where a gateway's part goes, by which Bot and for whom, as it is accepted: a late receipt belongs there even if the
/// Work has moved again or the conversation is closed by then.
async fn accept(conn: &mut SqliteConnection, r: &Request, who: &str) -> Result<()> {
    let moved: Option<String> = sqlx::query_scalar(
        "SELECT n.principal FROM personal_send_moves p JOIN personal_work_moves m ON m.id=p.location
         JOIN work_nodes n ON n.id=m.work WHERE p.execution=? AND p.operation=?",
    )
    .bind(&r.execution)
    .bind(&r.parent)
    .fetch_optional(&mut *conn)
    .await?;
    let sender = match moved {
        Some(principal) => principal,
        None => super::participation::self_binding(conn, &r.execution)
            .await?
            .map_or_else(|| who.to_owned(), |(origin, _, _)| origin),
    };
    let kept = sqlx::query(
        "INSERT INTO gateway_deliveries(namespace,child,entry,stage,sender,window)
         SELECT ?1,?2,d.id,i.bot_stage,?3,coalesce((SELECT generation FROM main_windows WHERE conversation=d.id),1)
         FROM entries d JOIN host_installations i ON i.plugin=?4 WHERE d.id=?5
         ON CONFLICT(namespace,child) DO UPDATE SET entry=entry",
    )
    .bind(&r.execution)
    .bind(&r.operation)
    .bind(sender)
    .bind(&r.plugin)
    .bind(r.args["route"]["entry"].as_str())
    .execute(conn)
    .await?
    .rows_affected();
    if kept != 1 {
        return Err("original delivery route unrecorded".into());
    }
    Ok(())
}
/// The conversation, Bot and sender a part was accepted with.
async fn accepted(
    conn: &mut SqliteConnection,
    exec: &str,
    operation: &str,
) -> Result<Option<(String, String, String)>> {
    Ok(sqlx::query_as(
        "SELECT entry,stage,sender FROM gateway_deliveries WHERE namespace=? AND child=?",
    )
    .bind(exec)
    .bind(operation)
    .fetch_optional(conn)
    .await?)
}
async fn gate(conn: &mut SqliteConnection, r: &Request, id: &str, generation: &str) -> Result<()> {
    let grant = grants::methods()["methods"]
        .get(&r.method)
        .and_then(|v| v["grant"].as_str())
        .ok_or("unknown delegated method")?;
    domain::active(conn, id, generation, grant).await?;
    let who = actor(conn, &r.execution).await?;
    effects::authorize(conn, &r.execution, &who, true).await?;
    if r.method == "command.invoke" {
        let bound:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM host_command_events WHERE execution=? AND path=? AND plugin=? AND generation=? AND state='queued')").bind(&r.execution).bind(&r.name).bind(id).bind(generation).fetch_one(&mut *conn).await?;
        if !bound {
            return Err("command has no original matched source".into());
        }
        if crate::ingress::group_recovery::source_closed(conn, &r.execution).await? {
            return Err(crate::ingress::group_recovery::Closed.into());
        }
    }
    if r.method == "tool.call" {
        let frozen:String=sqlx::query_scalar("SELECT m.body FROM execution_tool_views v JOIN tool_manifests m USING(revision) WHERE v.execution=?").bind(&r.execution).fetch_one(&mut *conn).await?;
        let manifest = crate::tools::registry::frozen(&frozen)?;
        let tool = manifest.get(&r.name).ok_or("unknown original tool")?;
        if tool
            .provider
            .as_ref()
            .is_none_or(|p| p.id != id || p.revision != r.revision)
            || !jsonschema::validator_for(&tool.schema)?.is_valid(&r.args)
        {
            return Err("plugin call outside original execution manifest".into());
        }
    }
    if r.method == "gateway.recall" {
        super::recall::check(
            conn,
            id,
            &r.execution,
            r.parent.as_deref().ok_or("missing recall parent")?,
            &r.args,
        )
        .await?;
    } else if r.method.starts_with("gateway.") {
        let mut own:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM host_installations i JOIN executions x ON x.id=? JOIN events e ON e.id=x.source AND e.bot_stage=i.bot_stage WHERE i.plugin=? AND x.original_actor=e.raw_actor)").bind(&r.execution).bind(id).fetch_one(&mut *conn).await?;
        let scene = match super::participation::self_binding(conn, &r.execution).await? {
            Some(scene) => Some(scene),
            None => super::notification::binding(conn, &r.execution).await?,
        };
        if let Some((_, entry, receiver)) = scene {
            own = r.args["route"]["entry"]==entry && sqlx::query_scalar::<_,bool>("SELECT EXISTS(SELECT 1 FROM host_installations i JOIN assignments s ON s.id=i.bot_stage JOIN accounts a ON a.id=s.account_id WHERE i.plugin=? AND i.bot_stage=? AND a.native=?)")
                .bind(id).bind(receiver).bind(r.args["route"]["bot"].as_str()).fetch_one(&mut *conn).await?;
        }
        if super::personal::delivery::gateway(conn, &r.execution, r.parent.as_deref(), id, &r.args)
            .await?
        {
            own = true;
        }
        if !own {
            return Err("gateway delivery requires original gateway source and route".into());
        }
        super::send::check_reply(conn, id, &r.args).await?;
        super::gateway_mentions::check(conn, id, &r.args).await?;
        super::native_route::check(conn, id, &r.execution, &r.args).await?;
        super::preparation::check(
            conn,
            id,
            generation,
            &r.execution,
            &r.method,
            r.parent.as_deref().zip(r.ordinal),
            &r.args,
        )
        .await?;
    }
    Ok(())
}
pub async fn status(
    conn: &mut SqliteConnection,
    id: &str,
    generation: &str,
    h: &str,
    method: &str,
) -> Result<Value> {
    let row=sqlx::query("SELECT c.*,i.revision AS current_revision FROM host_calls c JOIN host_installations i ON i.plugin=c.plugin WHERE c.handle=? AND c.plugin=?").bind(h).bind(id).fetch_one(&mut *conn).await?;
    let exec: String = row.try_get("execution")?;
    let who = actor(conn, &exec).await?;
    effects::authorize(conn, &exec, &who, false).await?;
    let kind: String = row.try_get("method")?;
    if !matches!(
        (method, kind.as_str()),
        ("tool.status", "tool.call")
            | (
                "gateway.part_status",
                "gateway.dispatch_part" | "gateway.prepare_part"
            )
    ) || row.try_get::<String, _>("revision")? != row.try_get::<String, _>("current_revision")?
    {
        return Err("handle outside method or original manifest".into());
    }
    if super::terminal_work::receipt(conn, h, id, generation).await?
        || super::external_search::receipt(conn, h, id, generation).await?
    {
        return Ok(json!({"handle":h,"state":row.try_get::<String,_>("state")?,"result":null}));
    }
    Ok(
        json!({"handle":h,"state":row.try_get::<String,_>("state")?,"result":row.try_get::<Option<String>,_>("result")?.as_deref().map(serde_json::from_str::<Value>).transpose()?}),
    )
}
/// The operation a Host call settles. A model call keeps its own name and arguments; the
/// Manager method and its arguments live on the host_calls row. Any other call is its own.
async fn identity(conn: &mut SqliteConnection, r: &Request) -> Result<(String, String)> {
    let stored: Option<(String, String)> = sqlx::query_as(
        "SELECT target,payload FROM operations WHERE namespace=? AND operation_id=?",
    )
    .bind(&r.execution)
    .bind(&r.operation)
    .fetch_optional(&mut *conn)
    .await?;
    if let Some((target, payload)) = stored
        && crate::tools::contract::Builtin::from_name(&target).is_some()
    {
        let runs = match crate::tools::lower::stored(&target, &payload) {
            Ok(crate::tools::lower::Request::Sandbox(method, _)) => method.rpc() == r.name,
            Ok(crate::tools::lower::Request::Search(q)) if q.url.is_some() => {
                r.name == crate::tools::contract::PAGE_READER
                    && r.plugin == "web-fetch"
                    && serde_json::from_str::<Value>(&payload)? == r.args
            }
            _ => false,
        };
        if !runs {
            return Err("original operation conflicts with new content".into());
        }
        return Ok((target, payload));
    }
    Ok((r.name.clone(), r.args.to_string()))
}
pub async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::Open(r) => {
            let install=sqlx::query("SELECT revision,generation FROM host_installations WHERE plugin=? AND enabled AND online").bind(&r.plugin).fetch_optional(&mut *conn).await?;
            let Some(install) = install else {
                // Disabled or away since the turn began (upstream capability_adapter.py:158-159); nothing was sent.
                return Err(if r.method == "tool.call" {
                    crate::tools::contract::Refusal::new(
                        "plugin_tool_denied",
                        "当前真实事件不能调用该插件工具",
                    )
                    .into()
                } else {
                    "original plugin instance unavailable".into()
                });
            };
            let revision: String = install.try_get("revision")?;
            let generation: String = install.try_get("generation")?;
            if revision != r.revision {
                return Err("plugin manifest differs from paid revision".into());
            }
            gate(conn, r, &r.plugin, &generation).await?;
            let who = actor(conn, &r.execution).await?;
            let selected = super::selected_processor::selected(r);
            let (target, payload) = if selected {
                super::selected_processor::original_call(conn, r).await?
            } else {
                identity(conn, r).await?
            };
            effects::apply(
                conn,
                &effects::Action::Intent {
                    execution: r.execution.clone(),
                    id: r.operation.clone(),
                    actor: who.clone(),
                    action: effects::Operation::External,
                    target,
                    payload,
                    parent: r.parent.clone(),
                    ordinal: r.ordinal,
                },
            )
            .await?;
            let original=sqlx::query("SELECT handle,plugin,revision,method,state FROM host_calls WHERE execution=? AND operation=?").bind(&r.execution).bind(&r.operation).fetch_optional(&mut *conn).await?;
            let handle = if let Some(row) = original {
                if row.try_get::<String, _>("plugin")? != r.plugin
                    || row.try_get::<String, _>("revision")? != revision
                    || row.try_get::<String, _>("method")? != r.method
                {
                    return Err("original plugin call conflicts".into());
                }
                let h: String = row.try_get("handle")?;
                if row.try_get::<String, _>("state")? == "not_dispatched" {
                    sqlx::query("UPDATE host_calls SET state='queued',generation=? WHERE handle=?")
                        .bind(&generation)
                        .bind(&h)
                        .execute(&mut *conn)
                        .await?;
                } else {
                    return Ok(
                        json!({"handle":h,"state":row.try_get::<String,_>("state")?,"send":false}),
                    );
                }
                h
            } else {
                let h = new_id(conn).await?;
                sqlx::query("INSERT INTO host_calls VALUES(?,?,?,?,?,?,?,?, 'queued',NULL)")
                    .bind(&h)
                    .bind(&r.plugin)
                    .bind(&revision)
                    .bind(&generation)
                    .bind(&r.execution)
                    .bind(&r.operation)
                    .bind(&r.method)
                    .bind(r.args.to_string())
                    .execute(&mut *conn)
                    .await?;
                h
            };
            if r.method == "gateway.dispatch_part" {
                accept(conn, r, &who).await?;
            }
            if r.method == "tool.call" {
                super::terminal_work::open(conn, r, &handle, &generation).await?;
                super::media::retain_inputs(conn, r, &handle).await?;
                sqlx::query("INSERT OR IGNORE INTO host_media_profiles VALUES(?,?)")
                    .bind(&handle)
                    .bind(r.vision)
                    .execute(&mut *conn)
                    .await?;
            }
            if selected {
                super::selected_processor::record(conn, r, &handle).await?;
                sqlx::query("INSERT OR IGNORE INTO host_media_profiles VALUES(?,?)")
                    .bind(&handle)
                    .bind(r.vision)
                    .execute(&mut *conn)
                    .await?;
            }
            let mut params = json!({"handle":handle,"operation":r.operation,"parent":r.parent,"ordinal":r.ordinal,"revision":revision,"name":r.name,"arguments":r.args});
            if matches!(
                r.method.as_str(),
                "gateway.plan_send" | "gateway.dispatch_part"
            ) {
                super::gateway_mentions::hold(conn, &r.plugin, &handle, &r.execution, &r.args)
                    .await?;
                super::gateway_mentions::project(&mut params)?;
            }
            super::gateway_text::project(&r.method, &mut params)?;
            grants::schema(&r.method, "host_to_plugin", &params)?;
            if r.method=="media.process" || (matches!(r.method.as_str(),"gateway.dispatch_part" | "gateway.prepare_part") && r.args.get("media").is_some()) || (r.method=="tool.call" && r.args.get("media").is_some() && sqlx::query_scalar::<_,bool>("SELECT EXISTS(SELECT 1 FROM host_installations i,json_each(i.grants) g WHERE i.plugin=? AND g.value='media.open')").bind(&r.plugin).fetch_one(&mut *conn).await?) {
                super::media::select(conn,r,&handle,&who).await?;
            }
            if matches!(
                r.method.as_str(),
                "gateway.dispatch_part" | "gateway.recall"
            ) {
                // For the gateway to end what depends on a forgotten message and nothing else. It is no part of the
                // call's own record, and too many go unsaid. What the chosen media depend on is bound by now.
                let sources: Vec<i64> = sqlx::query_scalar(
                    "SELECT source FROM executions WHERE id=?1 AND source IS NOT NULL
                     UNION SELECT event FROM main_dependencies WHERE execution=?1 LIMIT 1025",
                )
                .bind(&r.execution)
                .fetch_all(&mut *conn)
                .await?;
                if sources.len() <= 1024 {
                    params["arguments"]["sources"] = json!(sources);
                    grants::schema(&r.method, "host_to_plugin", &params)?;
                }
            }
            Ok(
                json!({"handle":handle,"generation":generation,"params":params,"state":"queued","send":true}),
            )
        }
        Change::Dispatch {
            handle,
            plugin,
            generation,
        } => {
            let row=sqlx::query("SELECT c.execution,c.operation,c.method,c.args FROM host_calls c JOIN host_installations i ON i.plugin=c.plugin AND i.revision=c.revision WHERE c.handle=? AND c.plugin=? AND c.generation=? AND c.state='queued'").bind(handle).bind(plugin).bind(generation).fetch_one(&mut *conn).await?;
            let method: String = row.try_get("method")?;
            let exec: String = row.try_get("execution")?;
            let who = actor(conn, &exec).await?;
            domain::active(
                conn,
                plugin,
                generation,
                grants::methods()["methods"][&method]["grant"]
                    .as_str()
                    .ok_or("unknown grant")?,
            )
            .await?;
            // The switch is read again where the command would leave. A group closed since the
            // command was queued refuses it here, and the refusal outlives a reopening: a disable
            // that settled the command refused holds after an enable too.
            let settled: bool = method == "command.invoke"
                && sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM host_command_events WHERE execution=? AND plugin=? AND 'command:'||event=? AND state='refused')")
                    .bind(&exec)
                    .bind(plugin)
                    .bind(row.get::<&str, _>("operation"))
                    .fetch_one(&mut *conn)
                    .await?;
            if method == "command.invoke"
                && (settled || crate::ingress::group_recovery::source_closed(conn, &exec).await?)
            {
                sqlx::query("UPDATE host_calls SET state='not_dispatched' WHERE handle=?")
                    .bind(handle)
                    .execute(&mut *conn)
                    .await?;
                sqlx::query("UPDATE host_command_events SET state='refused' WHERE execution=? AND plugin=? AND 'command:'||event=? AND state='queued'")
                    .bind(&exec)
                    .bind(plugin)
                    .bind(row.get::<&str, _>("operation"))
                    .execute(&mut *conn)
                    .await?;
                return Ok(json!({"refused":"group_closed"}));
            }
            if method == "gateway.recall" {
                let parent: String = sqlx::query_scalar(
                    "SELECT parent FROM operations WHERE namespace=? AND operation_id=?",
                )
                .bind(&exec)
                .bind(row.get::<String, _>("operation"))
                .fetch_one(&mut *conn)
                .await?;
                super::recall::check(
                    conn,
                    plugin,
                    &exec,
                    &parent,
                    &serde_json::from_str(row.try_get("args")?)?,
                )
                .await?;
            } else if method.starts_with("gateway.") {
                let args: Value = serde_json::from_str(row.try_get("args")?)?;
                super::send::check_reply(conn, plugin, &args).await?;
                super::gateway_mentions::check(conn, plugin, &args).await?;
                super::native_route::check(conn, plugin, &exec, &args).await?;
                let (parent, ordinal): (Option<String>, Option<i64>) = sqlx::query_as(
                    "SELECT parent,ordinal FROM operations WHERE namespace=? AND operation_id=?",
                )
                .bind(&exec)
                .bind(row.get::<&str, _>("operation"))
                .fetch_one(&mut *conn)
                .await?;
                super::personal::delivery::gateway(conn, &exec, parent.as_deref(), plugin, &args)
                    .await?;
                super::preparation::check(
                    conn,
                    plugin,
                    generation,
                    &exec,
                    &method,
                    parent.as_deref().zip(ordinal),
                    &args,
                )
                .await?;
            }
            if method == "tool.call" {
                super::external_search::before_dispatch(conn, handle).await?;
                // The Manager reads or writes a computer only while it is still the requester's.
                super::devices::recheck(conn, &exec, &serde_json::from_str(row.try_get("args")?)?)
                    .await?;
            }
            super::terminal_work::check(conn, handle, plugin, generation).await?;
            super::selected_processor::check(conn, handle).await?;
            let permit = effects::apply(
                conn,
                &effects::Action::Dispatch {
                    execution: exec,
                    id: row.try_get("operation")?,
                    actor: who,
                },
            )
            .await?;
            if permit["dispatch_now"] != true {
                return Err("operation already crossed dispatch boundary".into());
            }
            sqlx::query("UPDATE host_calls SET state='dispatched' WHERE handle=?")
                .bind(handle)
                .execute(conn)
                .await?;
            Ok(Value::Null)
        }
        Change::Unsent { handle, generation } => {
            sqlx::query("UPDATE host_calls SET state='not_dispatched' WHERE handle=? AND generation=? AND state='queued'").bind(handle).bind(generation).execute(conn).await?;
            Ok(Value::Null)
        }
        Change::Settle {
            handle,
            plugin,
            generation,
            body,
            error,
        } => {
            let row=sqlx::query("SELECT c.execution,c.operation,c.method,c.state,c.args,i.enabled,i.online,i.generation=c.generation AS same_generation FROM host_calls c JOIN host_installations i ON i.plugin=c.plugin
                WHERE c.handle=? AND c.plugin=? AND c.generation=?").bind(handle).bind(plugin).bind(generation).fetch_one(&mut *conn).await?;
            let exec: String = row.try_get("execution")?;
            let original_state: String = row.try_get("state")?;
            if !matches!(original_state.as_str(), "dispatched" | "unknown") {
                return Err("response is not for a dispatched call".into());
            }
            let method: String = row.try_get("method")?;
            let permitted = row.try_get::<bool, _>("enabled")?
                && row.try_get::<bool, _>("online")?
                && row.try_get::<bool, _>("same_generation")?;
            let who = actor(conn, &exec).await?;
            let publish = permitted
                && super::terminal_work::check(conn, handle, plugin, generation)
                    .await
                    .is_ok()
                && super::selected_processor::check(conn, handle).await.is_ok()
                && (method != "tool.call"
                    || super::devices::recheck(
                        conn,
                        &exec,
                        &serde_json::from_str(row.try_get("args")?)?,
                    )
                    .await
                    .is_ok())
                && effects::authorize(conn, &exec, &who, true).await.is_ok()
                && !source::execution_erased(conn, &exec, None).await?;
            let valid = !*error
                && jsonschema::validator_for(&grants::methods()["methods"][&method]["result"])?
                    .is_valid(body);
            let state = if *error || !valid {
                "unknown"
            } else if matches!(
                method.as_str(),
                "gateway.dispatch_part" | "gateway.prepare_part" | "gateway.recall"
            ) {
                body["state"].as_str().unwrap_or("unknown")
            } else if body["ok"] == false {
                "failed"
            } else {
                "confirmed"
            };
            let provider_state = if method == "tool.call" {
                super::external_search::tool_outcome(conn, handle, state).await?
            } else {
                state
            };
            let valid = valid && provider_state == state;
            let state = provider_state;
            let accepted = if method == "gateway.dispatch_part" {
                accepted(conn, &exec, row.try_get("operation")?).await?
            } else {
                None
            };
            // What went out without a record of where cannot be kept, quoted or taken back: nobody is told it was sent.
            let unrecorded = publish
                && state == "confirmed"
                && method == "gateway.dispatch_part"
                && accepted.is_none();
            let state = if unrecorded { "unknown" } else { state };
            let data = if publish && valid {
                body.clone()
            } else {
                json!({"unavailable":true})
            };
            // What came of a command is a fact of it, whether or not anybody may still be told, or in time.
            if valid && method == "tool.call" {
                let delivered = publish && original_state != "unknown";
                super::terminal_work::observed(conn, handle, body, delivered).await?;
            }
            if original_state == "unknown" {
                let saved = if publish && valid {
                    Some(data.to_string())
                } else {
                    None
                };
                if let Some((old, raw)) = sqlx::query_as::<_, (String, Option<String>)>(
                    "SELECT observed_state,body FROM host_late_receipts WHERE handle=?",
                )
                .bind(handle)
                .fetch_optional(&mut *conn)
                .await?
                {
                    if old != state || raw.is_some() && raw != saved {
                        return Err("conflicting late host receipt".into());
                    }
                } else {
                    sqlx::query("INSERT INTO host_late_receipts VALUES(?,?,?)")
                        .bind(handle)
                        .bind(state)
                        .bind(saved)
                        .execute(conn)
                        .await?;
                }
                return Ok(json!({"handle":handle,"state":"unknown","observed_state":state}));
            }
            let mut data = data;
            if state == "confirmed" && publish {
                super::media::project(conn, handle, &exec, &who, &method, &mut data).await?;
            }
            let outcome = match state {
                "confirmed" => effects::Outcome::Confirmed,
                "failed" => effects::Outcome::Failed,
                _ => effects::Outcome::Unknown,
            };
            effects::apply(
                conn,
                &effects::Action::Settle {
                    execution: exec.clone(),
                    id: row.try_get("operation")?,
                    outcome,
                    result: data.to_string(),
                },
            )
            .await?;
            if method == "gateway.recall" {
                super::recall::settled(conn, &exec, row.try_get("operation")?, state).await?;
            }
            if publish && state == "confirmed" && method == "gateway.dispatch_part" {
                let args: Value = serde_json::from_str(row.try_get("args")?)?;
                let entry = args["route"]["entry"]
                    .as_str()
                    .ok_or("missing original delivery route")?;
                if let Some(version) = args["media"]["artifact_id"].as_str() {
                    sqlx::query("INSERT OR IGNORE INTO social_part_versions SELECT ?1,?2,v.id FROM media_versions v JOIN host_media_selected sel ON sel.version=v.id AND sel.digest=v.digest WHERE sel.handle=?3 AND v.id=?4").bind(&exec).bind(row.get::<String,_>("operation")).bind(handle).bind(version).execute(&mut *conn).await?;
                }
                let parent: Option<String> = sqlx::query_scalar(
                    "SELECT parent FROM operations WHERE namespace=? AND operation_id=?",
                )
                .bind(&exec)
                .bind(row.get::<&str, _>("operation"))
                .fetch_one(&mut *conn)
                .await?;
                let mut body_kept = super::stickers::labelled(
                    conn,
                    &exec,
                    parent.as_deref().unwrap_or_default(),
                    &args["part"].to_string(),
                )
                .await?;
                crate::commands::secrets::kept(&mut body_kept);
                let body_kept = body_kept.to_string();
                let (kept, stage, sender) = accepted.ok_or("original delivery route unrecorded")?;
                if kept != entry {
                    return Err("original delivery scene changed".into());
                }
                sqlx::query("INSERT INTO social_outbound(stage,entry,locator,namespace,child,original_actor,body,observed_at) VALUES(?,?,?,?,?,?,?,CAST(unixepoch('subsec')*1000 AS INTEGER))")
                    .bind(stage).bind(entry).bind(body["locator"].as_str()).bind(&exec).bind(row.try_get::<String,_>("operation")?).bind(sender).bind(&body_kept).execute(&mut *conn).await?;
            }
            sqlx::query("UPDATE host_calls SET state=?,result=? WHERE handle=?")
                .bind(state)
                .bind(if publish {
                    Some(data.to_string())
                } else {
                    None
                })
                .bind(handle)
                .execute(conn)
                .await?;
            Ok(json!({"handle":handle,"state":state,"result":if publish{data}else{Value::Null}}))
        }
    }
}
