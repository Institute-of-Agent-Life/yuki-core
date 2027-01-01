use super::{
    Change,
    grants::{self, Install},
};
use crate::{Result, identity::new_id, ingress::admit};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::SqliteConnection;

pub(super) async fn granted(
    conn: &mut SqliteConnection,
    id: &str,
    generation: &str,
    grant: &str,
) -> Result<bool> {
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM host_installations i WHERE plugin=?1 AND generation=?2 AND online AND enabled AND EXISTS(SELECT 1 FROM json_each(i.grants) WHERE value=?3) AND (?3='forget.owner' OR (NOT EXISTS(SELECT 1 FROM host_cleanup_generations c WHERE c.plugin=i.plugin AND c.generation=i.generation) AND NOT EXISTS(SELECT 1 FROM owner_erasures e WHERE e.owner=i.plugin AND e.proof IS NULL))))").bind(id).bind(generation).bind(grant).fetch_one(conn).await?)
}

/// Whether the plugin still owes the forgetting of something, which is all it may do until then.
pub(super) async fn owes(conn: &mut SqliteConnection, id: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM owner_erasures WHERE owner=? AND proof IS NULL)",
    )
    .bind(id)
    .fetch_one(conn)
    .await?)
}

pub async fn active(
    conn: &mut SqliteConnection,
    id: &str,
    generation: &str,
    grant: &str,
) -> Result<()> {
    if !granted(conn, id, generation, grant).await? {
        return Err("plugin instance or grant unavailable".into());
    }
    Ok(())
}
pub(super) async fn close(conn: &mut SqliteConnection, id: &str, generation: &str) -> Result<()> {
    sqlx::query("UPDATE host_installations SET online=0 WHERE plugin=? AND generation=?")
        .bind(id)
        .bind(generation)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE host_calls SET state=CASE WHEN state='queued' THEN 'not_dispatched' ELSE 'unknown' END
        WHERE plugin=? AND generation=? AND state IN ('queued','dispatched')").bind(id).bind(generation).execute(&mut *conn).await?;
    sqlx::query("UPDATE operations SET state='unknown',result='null' WHERE (namespace,operation_id) IN(SELECT execution,operation FROM host_calls WHERE plugin=? AND generation=? AND state='unknown') AND state='dispatched'").bind(id).bind(generation).execute(&mut *conn).await?;
    sqlx::query("UPDATE model_attempts SET state='unknown',ever_unknown=1 WHERE state='dispatched' AND logical IN(SELECT logical FROM host_aux_requests WHERE plugin=? AND dispatched_generation=?)")
        .bind(id).bind(generation).execute(&mut *conn).await?;
    super::external_search::disconnected(conn, id, generation).await?;
    sqlx::query("UPDATE host_command_events SET state=CASE WHEN EXISTS(SELECT 1 FROM host_calls c WHERE c.execution=host_command_events.execution AND c.method='command.invoke' AND c.state='unknown') THEN 'unknown' ELSE 'unavailable' END WHERE plugin=? AND generation=? AND state='queued'").bind(id).bind(generation).execute(conn).await?;
    Ok(())
}
/// Marks an enabled plugin that PLUGIN_SYSTEM_ENABLED keeps off, until a start that runs it again.
const PAUSED: &str = "plugin-paused:";

async fn configure(
    conn: &mut SqliteConnection,
    installs: &[Install],
    off: &[String],
) -> Result<Value> {
    let previous: Vec<(String, String)> = sqlx::query_as(
        "SELECT plugin,generation FROM host_installations WHERE generation IS NOT NULL",
    )
    .fetch_all(&mut *conn)
    .await?;
    for (id, generation) in previous {
        close(conn, &id, &generation).await?;
    }
    sqlx::query("DELETE FROM core_meta WHERE key LIKE 'plugin-config-definition:%'")
        .execute(&mut *conn)
        .await?;
    sqlx::query(
        "UPDATE source_owners SET enabled=0 WHERE id IN(SELECT plugin FROM host_installations)",
    )
    .execute(&mut *conn)
    .await?;
    sqlx::query("DELETE FROM host_commands")
        .execute(&mut *conn)
        .await?;
    super::plugin_sessions::start(conn).await?;
    let names: Vec<_> = installs.iter().map(|i| &i.id).collect();
    sqlx::query("DELETE FROM core_meta WHERE key LIKE 'plugin-install:%' AND substr(key,16) NOT IN(SELECT value FROM json_each(?))").bind(serde_json::to_string(&names)?).execute(&mut *conn).await?;
    sqlx::query(
        "INSERT OR IGNORE INTO core_meta(key,value) SELECT ?1||plugin,'true' FROM host_installations
         WHERE enabled AND plugin IN(SELECT value FROM json_each(?2))",
    )
    .bind(PAUSED)
    .bind(serde_json::to_string(off)?)
    .execute(&mut *conn)
    .await?;
    sqlx::query("UPDATE host_installations SET enabled=0 WHERE plugin NOT IN(SELECT value FROM json_each(?))").bind(serde_json::to_string(&names)?).execute(&mut *conn).await?;
    // A plugin that neither runs nor waits was taken out of the configuration.
    let paused: Vec<String> = sqlx::query_scalar(
        "DELETE FROM core_meta WHERE key LIKE ?1||'%'
         AND substr(key,length(?1)+1) NOT IN(SELECT value FROM json_each(?2)) RETURNING substr(key,length(?1)+1)",
    )
    .bind(PAUSED)
    .bind(serde_json::to_string(off)?)
    .fetch_all(&mut *conn)
    .await?;
    for install in installs {
        settle(conn, install, paused.contains(&install.id)).await?;
    }
    Ok(json!({"configured":names}))
}
/// Register one plugin as a start does: with what is approved of it, and on or off as it was.
async fn settle(conn: &mut SqliteConnection, install: &Install, paused: bool) -> Result<()> {
    let approved = super::lifecycle::configure(conn, install).await?;
    let enabled =
        sqlx::query_scalar::<_, bool>("SELECT enabled FROM host_installations WHERE plugin=?")
            .bind(&install.id)
            .fetch_optional(&mut *conn)
            .await?
            .map(|enabled| enabled || paused)
            .unwrap_or(install.enabled);
    let decision = crate::operator::domain::get(conn, &format!("plugin-approval:{}", install.id))
        .await?
        .ok_or("missing_approval")?;
    register(
        conn,
        install,
        &approved,
        enabled && decision["approved"].is_array(),
    )
    .await
}

/// Register one plugin of a stopped Host, for the decision that follows. Whether it was on before, and with what
/// approved; None for one the Host never had.
pub(super) async fn known(
    conn: &mut SqliteConnection,
    install: &Install,
) -> Result<Option<(bool, Value)>> {
    let key = format!("{PAUSED}{}", install.id);
    let paused = crate::operator::domain::get(conn, &key).await?.is_some();
    let before: Option<(bool, String)> =
        sqlx::query_as("SELECT enabled,grants FROM host_installations WHERE plugin=?")
            .bind(&install.id)
            .fetch_optional(&mut *conn)
            .await?;
    settle(conn, install, paused).await?;
    before
        .map(|(enabled, grants)| Ok((enabled || paused, serde_json::from_str(&grants)?)))
        .transpose()
}

pub(super) async fn register(
    conn: &mut SqliteConnection,
    install: &Install,
    approved: &std::collections::BTreeSet<String>,
    enabled: bool,
) -> Result<()> {
    crate::operator::domain::put(
        conn,
        &format!("plugin-install:{}", install.id),
        &serde_json::to_value(install)?,
    )
    .await?;
    sqlx::query("DELETE FROM host_commands WHERE plugin=?")
        .bind(&install.id)
        .execute(&mut *conn)
        .await?;
    super::configuration::configure(conn, install).await?;
    super::aux_model::configure(conn, install).await?;
    super::participation::configure(conn, install).await?;
    super::maintenance::configure(conn, install).await?;
    super::plugin_sessions::configure(conn, install).await?;
    super::notification::configure(conn, install).await?;
    sqlx::query("INSERT INTO host_installations(plugin,namespace,platform,bot_stage,revision,grants,tools,enabled) VALUES(?,?,?,?,?,?,?,?)
          ON CONFLICT(plugin) DO UPDATE SET namespace=excluded.namespace,platform=excluded.platform,bot_stage=excluded.bot_stage,revision=excluded.revision,grants=excluded.grants,tools=excluded.tools,enabled=excluded.enabled")
          .bind(&install.id).bind(&install.namespace).bind(&install.platform).bind(&install.bot_stage).bind(install.revision()?).bind(serde_json::to_string(approved)?).bind(serde_json::to_string(&install.tools)?).bind(enabled).execute(&mut *conn).await?;
    for path in &install.commands {
        sqlx::query("INSERT INTO host_commands VALUES(?,?)")
            .bind(path)
            .bind(&install.id)
            .execute(&mut *conn)
            .await?;
    }
    if approved.contains("forget.owner") {
        sqlx::query("INSERT INTO source_owners(id,enabled) VALUES(?,?) ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled").bind(&install.id).bind(enabled).execute(&mut *conn).await?;
    }
    Ok(())
}
/// The path a plugin registered, the plugin, whether it runs, and as which generation.
pub(crate) type Command = (String, String, bool, Option<String>);

/// The plugin command this text calls.
pub(crate) async fn command(conn: &mut SqliteConnection, text: &str) -> Result<Option<Command>> {
    let token = text.split_whitespace().next().unwrap_or("");
    if !token.starts_with('/') {
        return Ok(None);
    }
    let alias = crate::commands::command(text)
        .is_some_and(|line| crate::commands::starts(line, &["trace", "export"]))
        .then_some("/ai/trace/export");
    Ok(sqlx::query_as("SELECT c.path,c.plugin,i.online AND i.enabled,i.generation FROM host_commands c JOIN host_installations i ON i.plugin=c.plugin WHERE (c.path=?1 OR substr(?1,1,length(c.path)+1)=c.path||'/' OR c.path=?2) AND EXISTS(SELECT 1 FROM json_each(i.grants) WHERE value='command.invoke') ORDER BY length(c.path) DESC LIMIT 1")
        .bind(token).bind(alias).fetch_optional(&mut *conn).await?)
}
pub(crate) async fn route_command(
    conn: &mut SqliteConnection,
    event: i64,
    (path, id, online, generation): &Command,
) -> Result<()> {
    // Claim once under the original human. The Main scheduler excludes this source even when offline.
    let claim = admit::claim(conn, event).await?;
    let exec = claim["execution"]
        .as_str()
        .ok_or("command lacks original execution")?;
    sqlx::query("INSERT INTO host_command_events(event,plugin,path,execution,state,generation) VALUES(?,?,?,?,?,?)")
            .bind(event)
            .bind(id)
            .bind(path)
            .bind(exec)
            .bind(if *online { "queued" } else { "unavailable" }).bind(generation)
            .execute(conn)
            .await?;
    Ok(())
}
async fn inbound(
    conn: &mut SqliteConnection,
    id: &str,
    generation: &str,
    p: &Value,
    status: bool,
) -> Result<Value> {
    active(conn, id, generation, "gateway.inbound").await?;
    let (namespace, platform, bot): (String, String, String) = sqlx::query_as(
        "SELECT namespace,platform,bot_stage FROM host_installations WHERE plugin=?",
    )
    .bind(id)
    .fetch_one(&mut *conn)
    .await?;
    let sender = p["sender"].as_str().ok_or("native sender required")?;
    let locator = json!([
        bot,
        p["space"],
        p["topic"],
        sender,
        p["source"],
        p["native_version"]
    ])
    .to_string();
    let key = format!("{:x}", Sha256::digest(locator.as_bytes()));
    if status {
        let (event, accepted): (i64, bool) =
            sqlx::query_as("SELECT event,accepted FROM host_ingress WHERE plugin=? AND source=?")
                .bind(id)
                .bind(key)
                .fetch_one(&mut *conn)
                .await?;
        if crate::privacy::source::is_erased(conn, event).await? {
            return Ok(json!({"event":event,"accepted":false,"erased":true}));
        }
        let mut receipt = json!({"event":event,"accepted":accepted});
        if let Some((path, state)) = sqlx::query_as::<_, (String, String)>(
            "SELECT path,state FROM host_command_events WHERE event=?",
        )
        .bind(event)
        .fetch_optional(conn)
        .await?
        {
            receipt["command"] = json!({"path":path,"state":state});
        }
        return Ok(receipt);
    }
    let bot_ok:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE s.id=? AND s.kind='self' AND s.status='active' AND a.platform=? AND a.namespace=?)").bind(&bot).bind(&platform).bind(&namespace).fetch_one(&mut *conn).await?;
    if !bot_ok {
        return Err("gateway bot does not belong to this installed namespace".into());
    }
    let media = super::gateway_media::inbound_identity(conn, id, generation, p).await?;
    let account = new_id(conn).await?;
    let sender = crate::identity::native(&platform, sender);
    sqlx::query("INSERT INTO accounts(id,platform,namespace,native) VALUES(?,?,?,?) ON CONFLICT(platform,namespace,native) DO NOTHING").bind(account).bind(&platform).bind(&namespace).bind(sender).execute(&mut *conn).await?;
    let account: String =
        sqlx::query_scalar("SELECT id FROM accounts WHERE platform=? AND namespace=? AND native=?")
            .bind(&platform)
            .bind(&namespace)
            .bind(sender)
            .fetch_one(&mut *conn)
            .await?;
    let mut said = p["segments"].clone();
    let previews = crate::media::previews::take(&mut said)?;
    let known: bool =
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM host_ingress WHERE plugin=? AND source=?)")
            .bind(id)
            .bind(&key)
            .fetch_one(&mut *conn)
            .await?;
    let facts = crate::media::facts::take(p, &mut said, known);
    let mut segments: Vec<admit::Segment> = serde_json::from_value(said)?;
    for segment in &mut segments {
        if let admit::Segment::Mention {
            account, native, ..
        } = segment
        {
            if account.is_some() {
                return Err("gateway cannot supply core account IDs".into());
            }
            if let Some(native) = native {
                *account = sqlx::query_scalar(
                    "SELECT id FROM accounts WHERE platform=? AND namespace=? AND native=?",
                )
                .bind(&platform)
                .bind(&namespace)
                .bind(crate::identity::native(&platform, native))
                .fetch_optional(&mut *conn)
                .await?;
            }
        }
    }
    let frame = admit::Frame {
        source: key.clone(),
        native_id: p["native_id"].as_str().map(String::from),
        account,
        bot_stage: bot,
        space: p["space"]
            .as_str()
            .map(|space| json!([platform, namespace, space]).to_string()),
        topic: p["topic"].as_str().map(String::from),
        occurred: p["occurred"].as_i64(),
        observed: i64::try_from(
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)?
                .as_millis(),
        )?,
        kind: serde_json::from_value(p["kind"].clone())?,
        segments,
        sender: p
            .get("sender_profile")
            .map(|value| serde_json::from_value(value.clone()))
            .transpose()?,
        answer_work_id: None,
        reply_bot: None,
        text: None,
        group_name: None,
    };
    let (result, created) = crate::ingress::group_recovery::admit_native(
        conn,
        id,
        &platform,
        frame,
        p["accept"].as_bool().unwrap_or(false),
    )
    .await?;
    if result["stayed_behind"] == true {
        // An upgrade left it out, so there is no message to keep a receipt for.
        return Ok(result);
    }
    sqlx::query("INSERT INTO host_ingress VALUES(?,?,?,?) ON CONFLICT(plugin,source) DO UPDATE SET accepted=excluded.accepted WHERE host_ingress.event=excluded.event")
       .bind(id).bind(key).bind(result["event"].as_i64()).bind(result["accepted"]==true).execute(&mut *conn).await?;
    super::native_route::record(
        conn,
        id,
        p,
        media.as_ref(),
        result["event"].as_i64().ok_or("missing gateway event")?,
        created,
    )
    .await?;
    if created && let Some(event) = result["event"].as_i64() {
        if p["kind"] == "edit" {
            crate::media::previews::edited(conn, event, &previews, facts.quotes()).await?;
        } else {
            crate::media::previews::record(conn, event, &previews).await?;
        }
        facts.record(conn, event).await?;
    }
    if let Some(identity) = media {
        super::gateway_media::record(
            conn,
            id,
            p,
            &identity,
            result["event"].as_i64().ok_or("missing gateway event")?,
            !created,
        )
        .await?;
    }
    Ok(result)
}
pub async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::ActivityDispatch(gate, plugin, generation) => {
            super::activity::authorize(conn, plugin, generation, gate).await
        }
        Change::Reported(event, state) => {
            sqlx::query("UPDATE host_command_events SET reply_state=? WHERE event=? AND state='unavailable' AND reply_state IS NULL").bind(state).bind(event).execute(conn).await?;
            Ok(Value::Null)
        }
        Change::LimitReported(event, state) => {
            sqlx::query("UPDATE executions SET state='completed' WHERE state='pending' AND id=(SELECT execution FROM limited_inputs WHERE event=? AND reply_state IS NULL)")
                .bind(event)
                .execute(&mut *conn)
                .await?;
            sqlx::query(
                "UPDATE limited_inputs SET reply_state=? WHERE event=? AND reply_state IS NULL",
            )
            .bind(state)
            .bind(event)
            .execute(conn)
            .await?;
            Ok(Value::Null)
        }
        Change::Sticker(change) => super::stickers::apply(conn, change).await,
        Change::PluginSend(change) => super::plugin_sends::apply(conn, change).await,
        Change::Vision(change) => super::vision::plugins::apply(conn, change).await,
        Change::CommandDone(event, state) => {
            sqlx::query("UPDATE host_command_events SET state=? WHERE event=? AND state='queued'")
                .bind(state)
                .bind(event)
                .execute(conn)
                .await?;
            Ok(Value::Null)
        }
        Change::FetchDispatch(gate, plugin, generation) => {
            gate.check(conn, plugin, generation).await?;
            // From here the gateway may hold the picture, so it is told when the message is forgotten.
            if granted(conn, plugin, generation, "forget.owner").await? {
                let source = gate.source();
                let item = format!("gateway-media:{source}");
                crate::privacy::source::notify(conn, plugin, &item, source).await?;
            }
            Ok(Value::Null)
        }
        Change::Configure(installs, off) => {
            crate::operator::domain::put(conn, "external-search-enabled", &json!(false)).await?;
            configure(conn, installs, off).await
        }
        Change::Start(id, cleanup, declaration) => {
            let install = crate::operator::domain::get(conn, &format!("plugin-install:{id}"))
                .await?
                .ok_or("plugin_not_installed")?;
            if crate::memory::scope::hash(&install) != *declaration {
                return Err("plugin installation changed".into());
            }
            let pending = owes(conn, id).await?;
            if pending != *cleanup {
                return Err("plugin launch mode disagrees with erasure watermark".into());
            }
            let instance = new_id(conn).await?;
            if sqlx::query(
                "UPDATE host_installations SET generation=?,online=0 WHERE plugin=? AND enabled",
            )
            .bind(&instance)
            .bind(id)
            .execute(&mut *conn)
            .await?
            .rows_affected()
                != 1
            {
                return Err("plugin disabled".into());
            }
            if *cleanup {
                sqlx::query("INSERT INTO host_cleanup_generations VALUES(?,?)")
                    .bind(id)
                    .bind(&instance)
                    .execute(&mut *conn)
                    .await?;
            }
            Ok(json!(instance))
        }
        Change::Online(id, instance) => {
            if sqlx::query("UPDATE host_installations SET online=1 WHERE plugin=? AND generation=? AND enabled AND (NOT EXISTS(SELECT 1 FROM owner_erasures e WHERE e.owner=host_installations.plugin AND e.proof IS NULL) OR EXISTS(SELECT 1 FROM host_cleanup_generations c WHERE c.plugin=host_installations.plugin AND c.generation=host_installations.generation))").bind(id).bind(instance).execute(conn).await?.rows_affected()!=1{return Err("plugin instance superseded".into());}
            Ok(Value::Null)
        }
        Change::Close(id, instance) => {
            close(conn, id, instance).await?;
            Ok(Value::Null)
        }
        Change::Enable(id, enabled) => {
            if *enabled {
                let approval = crate::operator::domain::get(conn, &format!("plugin-approval:{id}"))
                    .await?
                    .ok_or("precondition_failed")?;
                if !approval["approved"].is_array()
                    || crate::operator::domain::get(conn, &format!("plugin-install:{id}"))
                        .await?
                        .is_none()
                {
                    return Err("precondition_failed".into());
                }
            }
            let g: Option<String> =
                sqlx::query_scalar("SELECT generation FROM host_installations WHERE plugin=?")
                    .bind(id)
                    .fetch_one(&mut *conn)
                    .await?;
            if !enabled && let Some(g) = g {
                close(conn, id, &g).await?;
            }
            sqlx::query("DELETE FROM core_meta WHERE key=?")
                .bind(format!("{PAUSED}{id}"))
                .execute(&mut *conn)
                .await?;
            sqlx::query("UPDATE host_installations SET enabled=? WHERE plugin=?")
                .bind(enabled)
                .bind(id)
                .execute(&mut *conn)
                .await?;
            sqlx::query("UPDATE source_owners SET enabled=? AND EXISTS(SELECT 1 FROM host_installations,json_each(grants) WHERE plugin=? AND value='forget.owner') WHERE id=?")
                .bind(enabled)
                .bind(id)
                .bind(id)
                .execute(conn)
                .await?;
            Ok(json!({"enabled":enabled}))
        }
        Change::ForgetResult {
            plugin,
            generation,
            key,
            watermark,
            proof,
        } => {
            active(conn, plugin, generation, "forget.owner").await?;
            crate::privacy::apply(
                conn,
                &crate::privacy::Action::Ack {
                    owner: plugin.clone(),
                    key: key.clone(),
                    watermark: *watermark,
                    proof: proof.clone(),
                },
            )
            .await
        }
        Change::Callback(id, instance, method, params, admitted_digest) => {
            let def = grants::schema(method, "plugin_to_host", params)?;
            active(conn, id, instance, def["grant"].as_str().unwrap()).await?;
            let result = match method.as_str() {
                "plugin.config.get" | "plugin.secrets.get" => {
                    super::configuration::callback(
                        conn,
                        (id.as_str(), instance.as_str()),
                        method,
                        params,
                    )
                    .await
                }
                "plugin.config.set" => {
                    super::configuration::set(conn, (id.as_str(), instance.as_str()), params).await
                }
                "storage.get" | "storage.list" | "storage.compare_and_set" | "storage.delete" => {
                    super::storage::callback(conn, (id.as_str(), instance.as_str()), method, params)
                        .await
                }
                "gateway.inbound" | "gateway.status" => {
                    inbound(conn, id, instance, params, method == "gateway.status").await
                }
                "tool.status" | "gateway.part_status" => {
                    super::calls::status(
                        conn,
                        id,
                        instance,
                        params["handle"].as_str().unwrap(),
                        method,
                    )
                    .await
                }
                "search.begin" | "search.finish" | "search.status" => {
                    super::external_search::callback(conn, id, instance, method, params).await
                }
                "terminal.scope" | "terminal.bind" => {
                    super::terminal_work::callback(conn, id, instance, method, params).await
                }
                "media.open" | "media.publish" => {
                    super::media::callback(conn, id, instance, method, params).await
                }
                "gateway.read_text" | "gateway.read_mentions" => {
                    super::gateway_text::callback(
                        conn,
                        id,
                        instance,
                        params,
                        method == "gateway.read_mentions",
                        admitted_digest.as_deref(),
                    )
                    .await
                }
                "device.auth" | "device.connect" | "device.check" | "device.close" | "work.get"
                | "work.input" | "work.cancel" | "native.notify" | "native.queryAck" => {
                    super::personal::callback(conn, id, instance, method, params).await
                }
                "forget.ack" => {
                    crate::privacy::apply(
                        conn,
                        &crate::privacy::Action::Ack {
                            owner: id.clone(),
                            key: params["key"].as_str().unwrap().into(),
                            watermark: params["watermark"].as_i64().ok_or("invalid watermark")?,
                            proof: params["proof"].as_str().unwrap().into(),
                        },
                    )
                    .await
                }
                _ => Err("undeclared plugin method".into()),
            }?;
            if !jsonschema::validator_for(&def["result"])?.is_valid(&result) {
                return Err("host result violates advertised schema".into());
            }
            Ok(result)
        }
        Change::PluginSession(change) => super::plugin_sessions::apply(conn, change).await,
        Change::Notification(change) => super::notification::apply(conn, change).await,
        Change::Maintenance(change) => super::maintenance::apply(conn, change).await,
        Change::Participation(change) => super::participation::apply(conn, change).await,
        Change::AuxModel(change) => super::aux_model::apply(conn, change).await,
        Change::Call(call) => super::calls::apply(conn, call).await,
        Change::CommandFound(found) => Ok(json!(super::terminal_work::found(conn, found).await?)),
    }
}
