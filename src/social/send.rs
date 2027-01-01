use super::content;
use crate::{Result, runtime::effects};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub struct Route {
    pub entry: String,
    pub stage: String,
    pub target: i64,
    pub private_stage: Option<String>,
    pub group: bool,
    pub window: i64,
    pub revision: Option<i64>,
}
pub async fn route(conn: &mut SqliteConnection, exec: &str, actor: &str) -> Result<Route> {
    effects::authorize(conn, exec, actor, true).await?;
    if actor.starts_with("proactive:") {
        return crate::runtime::main::watchdog::route(conn, exec).await;
    }
    if let Some(route) = crate::runtime::main::wakeup::route(conn, exec).await? {
        return Ok(route);
    }
    if let Some(route) = crate::host::notification::qq_route(conn, exec).await? {
        return Ok(route);
    }
    if let Some(route) = crate::host::participation::self_group_route(conn, exec).await? {
        return Ok(route);
    }
    if let Some(route) = crate::work::schedule::due::self_group_route(conn, exec).await? {
        return Ok(route);
    }
    if let Some(route) = crate::work::schedule::due::private_route(conn, exec).await? {
        return Ok(route);
    }
    let r=sqlx::query("WITH RECURSIVE owners(id) AS(SELECT ? UNION SELECT o.parent FROM owners f JOIN executions x ON x.id=f.id JOIN main_origins o ON o.ref=x.origin WHERE o.parent IS NOT NULL)
        SELECT e.id,e.entry_id,e.bot_stage,e.actor_stage,e.envelope,e.raw_actor,entry.scope,entry.space,ac.native AS human,bot.namespace,bot.native AS receiver,
        coalesce(t.window,w.generation,1) AS generation,coalesce(w.generation,1) AS current_window
        FROM owners f JOIN executions x ON x.id=f.id JOIN events e ON e.id=x.source JOIN entries entry ON entry.id=e.entry_id AND entry.closed_at IS NULL
        JOIN accounts ac ON ac.id=e.account_id JOIN assignments bs ON bs.id=e.bot_stage JOIN accounts bot ON bot.id=bs.account_id AND bot.platform='qq'
        LEFT JOIN main_turns t ON t.execution=? LEFT JOIN main_windows w ON w.conversation=entry.id")
        .bind(exec).bind(exec).fetch_one(&mut *conn).await?;
    let window: i64 = r.try_get("generation")?;
    if window != r.try_get::<i64, _>("current_window")? {
        return Err("original conversation generation changed".into());
    }
    let group = r.try_get::<String, _>("scope")? == "group";
    let envelope: Value = serde_json::from_str(r.try_get("envelope")?)?;
    let destination = envelope["reply_bot"]
        .as_str()
        .ok_or("no unique original receiver")?;
    let destination = crate::identity::native("qq", destination);
    let stage:String=sqlx::query_scalar("SELECT s.id FROM assignments s JOIN accounts a ON a.id=s.account_id WHERE a.platform='qq' AND a.namespace=? AND a.native=? AND s.status='active' AND s.kind='self'")
        .bind(r.try_get::<String,_>("namespace")?).bind(destination).fetch_one(&mut *conn).await?;
    if !group && stage != r.try_get::<String, _>("bot_stage")? {
        return Err("private receiver changed".into());
    }
    let (target, revision) = if group {
        // The group however its entry spelled it: its route and its OneBot target by its number.
        let namespace: String = r.try_get("namespace")?;
        let group =
            crate::ingress::group_recovery::Group::parse(r.try_get("space")?, "qq", &namespace)?
                .filter(|group| group.namespace == namespace)
                .ok_or("invalid original QQ space")?;
        let route =
            crate::ingress::group_recovery::route(conn, &group.namespace, &group.native).await?;
        if route.as_ref().is_some_and(|(pin, _, enabled)| {
            !enabled || pin.as_ref().is_some_and(|pin| *pin != stage)
        }) {
            return Err("group route changed".into());
        }
        (group.id()?, route.map(|(_, rev, _)| rev))
    } else {
        (r.try_get::<String, _>("human")?.parse()?, None)
    };
    Ok(Route {
        entry: r.try_get("entry_id")?,
        stage,
        target,
        private_stage: if group {
            None
        } else {
            r.try_get("actor_stage")?
        },
        group,
        window,
        revision,
    })
}

async fn prepare(
    conn: &mut SqliteConnection,
    exec: &str,
    id: &str,
    actor: &str,
    r: &Route,
    limits: super::split::Limits,
) -> Result<()> {
    let op = sqlx::query(
        "SELECT action,target,payload,state FROM operations WHERE namespace=? AND operation_id=?",
    )
    .bind(exec)
    .bind(id)
    .fetch_one(&mut *conn)
    .await?;
    if op.try_get::<String, _>("action")? != "external"
        || op.try_get::<String, _>("target")? != "send"
    {
        return Err("original operation is not a send".into());
    }
    if op.try_get::<String, _>("state")? != "intent" {
        return Err("original operation already has a dispatch owner".into());
    }
    let mut msg = content::Message::delivered(conn, exec, id, op.try_get("payload")?).await?;
    msg.text = content::outbound_text(&msg.text);
    let mut parts = content::plan(conn, exec, r, &msg, limits).await?;
    // A sticker alone has no message to carry the quote yet; its own send takes it.
    if let Some(source) = msg
        .reply_to
        .filter(|_| !parts.is_empty() || msg.sticker.is_none())
    {
        // Only the account that received the message can quote it by its number; any other sends without a quote.
        let locator: Option<Option<String>> = sqlx::query_scalar(
            "SELECT (SELECT l.native_id FROM event_locators l JOIN assignments heard ON heard.id=l.receiver
               JOIN assignments sender ON sender.account_id=heard.account_id WHERE l.event_id=e.id AND sender.id=?2
               ORDER BY l.receiver<>?2 LIMIT 1)
             FROM events e WHERE e.id=?1 AND e.entry_id=?3 AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)",
        )
        .bind(source)
        .bind(&r.stage)
        .bind(&r.entry)
        .fetch_optional(&mut *conn)
        .await?;
        let Some(locator) = locator else {
            return Err(crate::tools::contract::Refusal::new(
                "reply_event_unavailable",
                "要引用的消息不在这个会话里或已不可用，未发送。",
            )
            .into());
        };
        // A file is no message that can carry a quote: the ledger keeps what it answers, and its caption has the quote.
        if let Some(first) = parts
            .first_mut()
            .filter(|part| !part.quotable || locator.is_none())
        {
            first.params["answers"] = json!(source);
        }
        if let Some(locator) = locator
            && let Some(message) = parts
                .iter_mut()
                .find(|part| part.quotable)
                .and_then(|part| part.params["message"].as_array_mut())
        {
            message.insert(0, json!({"type":"reply","data":{"id":locator}}));
        }
    }
    sqlx::query("INSERT INTO social_plans(namespace,operation_id,actor,entry,stage,recipient_stage,native_target,scope,window,route_revision) VALUES(?,?,?,?,?,?,?,?,?,?)")
        .bind(exec).bind(id).bind(actor).bind(&r.entry).bind(&r.stage).bind(&r.private_stage).bind(r.target.to_string())
        .bind(if r.group{"group"}else{"private"}).bind(r.window).bind(r.revision).execute(&mut *conn).await?;
    for (i, p) in parts.iter().enumerate() {
        let child = crate::identity::new_id(conn).await?;
        sqlx::query("INSERT INTO operations(namespace,operation_id,action,target,payload,parent,ordinal,state) VALUES(?,?,'external',?,?,?,?,'intent')")
            .bind(exec).bind(&child).bind(&p.action).bind(content::wire(p.params.clone()).to_string()).bind(id).bind(i as i64).execute(&mut *conn).await?;
        sqlx::query("INSERT INTO social_parts(namespace,operation_id,ordinal,child,wire_action,params,state) VALUES(?,?,?,?,?,?,'prepared')")
            .bind(exec).bind(id).bind(i as i64).bind(&child).bind(&p.action).bind(p.params.to_string()).execute(&mut *conn).await?;
        if let Some(version) = &p.version {
            crate::media::bind_version_sources(conn, exec, version).await?;
            sqlx::query("INSERT INTO social_part_versions VALUES(?,?,?)")
                .bind(exec)
                .bind(&child)
                .bind(version)
                .execute(&mut *conn)
                .await?;
        }
    }
    if let Some(img) = &msg.sticker {
        let place = (r.stage.as_str(), r.entry.as_str(), r.window);
        let ordinal = parts.len() as i64;
        picture(conn, (exec, id, actor), place, img, ordinal, ordinal > 0).await?;
    }
    sqlx::query("UPDATE operations SET state='dispatched' WHERE namespace=? AND operation_id=? AND state='intent'").bind(exec).bind(id).execute(conn).await?;
    Ok(())
}

/// Records the picture a planned send asks for beside its text: the sticker plugin chooses it, and
/// it is sent on its own. Without a library a send with text goes without it, and one that is
/// nothing else is refused. `place` is the receiver, the conversation and its window.
async fn picture(
    conn: &mut SqliteConnection,
    (exec, id, actor): (&str, &str, &str),
    (stage, entry, window): (&str, &str, i64),
    img: &content::Emoji,
    ordinal: i64,
    spoken: bool,
) -> Result<()> {
    let selected:Option<(String,String)>=sqlx::query_as("SELECT s.owner,s.digest FROM social_image_selection s JOIN source_owners o ON o.id=s.owner AND o.enabled WHERE s.singleton=1").fetch_optional(&mut *conn).await?;
    let selected = match selected {
        Some(chosen) => Some(chosen),
        None => crate::host::stickers::owner(conn).await?,
    };
    let Some((owner, digest)) = selected else {
        return if spoken {
            Ok(())
        } else {
            Err(
                crate::tools::contract::Refusal::new(NO_LIBRARY, "这里没有可用的表情库，未发送。")
                    .into(),
            )
        };
    };
    let child = crate::identity::new_id(conn).await?;
    sqlx::query("INSERT INTO operations(namespace,operation_id,action,target,payload,parent,ordinal,state) VALUES(?,?,'external','selected_image',?,?,?,'intent')")
        .bind(exec).bind(&child).bind(serde_json::to_string(img)?).bind(id).bind(ordinal).execute(&mut *conn).await?;
    sqlx::query("INSERT INTO social_images(namespace,operation_id,child,goal,emotion,actor,stage,entry,window,owner,digest) VALUES(?,?,?,?,?,?,?,?,?,?,?)")
        .bind(exec).bind(id).bind(child).bind(&img.goal).bind(&img.emotion).bind(actor).bind(stage).bind(entry).bind(window).bind(&owner).bind(&digest).execute(&mut *conn).await?;
    Ok(())
}

/// Where a send that leaves through an installed gateway or the App goes.
pub(crate) struct Place {
    pub stage: String,
    pub entry: String,
    pub recipient: Option<String>,
    pub native: String,
    pub group: bool,
    pub window: i64,
}

/// The picture of a send outside QQ. Its text is planned and sent by the gateway or the App; this
/// keeps the plan its picture hangs on. A send resumed after an interruption has it already.
pub(crate) async fn picture_elsewhere(
    conn: &mut SqliteConnection,
    (exec, id, actor): (&str, &str, &str),
    at: &Place,
    img: &content::Emoji,
    spoken: bool,
) -> Result<()> {
    let planned = sqlx::query("INSERT OR IGNORE INTO social_plans(namespace,operation_id,actor,entry,stage,recipient_stage,native_target,scope,window,route_revision) VALUES(?,?,?,?,?,?,?,?,?,NULL)")
        .bind(exec).bind(id).bind(actor).bind(&at.entry).bind(&at.stage).bind(&at.recipient).bind(&at.native)
        .bind(if at.group { "group" } else { "private" }).bind(at.window).execute(&mut *conn).await?.rows_affected();
    if planned == 0 {
        return Ok(());
    }
    // Past every ordinal a gateway's own plan and parts can take under this send.
    let place = (at.stage.as_str(), at.entry.as_str(), at.window);
    picture(conn, (exec, id, actor), place, img, 1 << 20, spoken).await
}

/// A sticker goes exactly where the send that asked for it went: the same receiver, conversation, person and window,
/// and the same revision of the route, where it has one.
/// Any other send may go anywhere its own route says.
pub(crate) async fn follows(
    conn: &mut SqliteConnection,
    exec: &str,
    id: &str,
    (stage, entry, window): (&str, &str, i64),
    recipient: Option<&str>,
    native: &str,
    revision: Option<i64>,
) -> Result<()> {
    let same: Option<bool> = sqlx::query_scalar(
        "SELECT p.stage=?3 AND p.entry=?4 AND p.window=?5 AND p.recipient_stage IS ?6 AND p.native_target=?7 AND p.route_revision IS ?8
         FROM social_images i JOIN social_plans p ON p.namespace=i.namespace AND p.operation_id=i.operation_id
         WHERE i.namespace=?1 AND i.delivery=?2",
    )
    .bind(exec)
    .bind(id)
    .bind(stage)
    .bind(entry)
    .bind(window)
    .bind(recipient)
    .bind(native)
    .bind(revision)
    .fetch_optional(conn)
    .await?;
    if same == Some(false) {
        return Err(super::destination::Refused("emoji_route_changed").into());
    }
    Ok(())
}

pub async fn inspect(
    conn: &mut SqliteConnection,
    exec: &str,
    id: &str,
    actor: &str,
) -> Result<Value> {
    effects::authorize(conn, exec, actor, false).await?;
    let plan=sqlx::query("SELECT p.entry,p.stage,p.window,o.state FROM social_plans p JOIN operations o ON o.namespace=p.namespace AND o.operation_id=p.operation_id WHERE p.namespace=? AND p.operation_id=?")
        .bind(exec).bind(id).fetch_one(&mut *conn).await?;
    let rows=sqlx::query("SELECT ordinal,child,state,locator,error FROM social_parts WHERE namespace=? AND operation_id=? ORDER BY ordinal")
        .bind(exec).bind(id).fetch_all(&mut *conn).await?;
    let parts=rows.iter().map(|r|Ok(json!({"ordinal":r.try_get::<i64,_>("ordinal")?,"child":r.try_get::<String,_>("child")?,"state":r.try_get::<String,_>("state")?,"locator":r.try_get::<Option<String>,_>("locator")?,"error":r.try_get::<Option<String>,_>("error")?}))).collect::<Result<Vec<_>>>()?;
    let image=sqlx::query("SELECT child,goal,actor,stage,entry,window,state,owner,digest,delivery,error FROM social_images WHERE namespace=? AND operation_id=?")
        .bind(exec).bind(id).fetch_optional(conn).await?.map(|row|->Result<Value>{Ok(json!({"child":row.try_get::<String,_>("child")?,"goal":row.try_get::<String,_>("goal")?,
            "actor":row.try_get::<String,_>("actor")?,"stage":row.try_get::<String,_>("stage")?,"entry":row.try_get::<String,_>("entry")?,"window":row.try_get::<i64,_>("window")?,"owner":row.try_get::<String,_>("owner")?,"digest":row.try_get::<String,_>("digest")?,"state":row.try_get::<String,_>("state")?,
            "delivery":row.try_get::<Option<String>,_>("delivery")?,"error":row.try_get::<Option<String>,_>("error")?}))}).transpose()?;
    Ok(
        json!({"operation":id,"execution":exec,"entry":plan.try_get::<String,_>("entry")?,"stage":plan.try_get::<String,_>("stage")?,"window":plan.try_get::<i64,_>("window")?,"state":plan.try_get::<String,_>("state")?,"parts":parts,"image":image}),
    )
}

pub async fn next(
    conn: &mut SqliteConnection,
    exec: &str,
    id: &str,
    actor: &str,
    session: Option<u64>,
    limits: super::split::Limits,
) -> Result<Value> {
    let frozen=sqlx::query("SELECT stage,recipient_stage,native_target,entry,window,route_revision FROM social_plans WHERE namespace=? AND operation_id=?")
        .bind(exec).bind(id).fetch_optional(&mut *conn).await?;
    if frozen.is_some() {
        let receipt = inspect(conn, exec, id, actor).await?;
        if receipt["state"] != "dispatched"
            || receipt["parts"]
                .as_array()
                .is_some_and(|p| p.iter().any(|x| x["state"] == "dispatched"))
        {
            return Ok(json!({"receipt":receipt}));
        }
    }
    let (route, source) = super::destination::select(conn, exec, actor, id).await?;
    if let Some(row) = frozen {
        if row.try_get::<String, _>("stage")? != route.stage
            || row.try_get::<String, _>("entry")? != route.entry
            || row.try_get::<Option<String>, _>("recipient_stage")? != route.private_stage
            || row.try_get::<i64, _>("window")? != route.window
            || row.try_get::<Option<i64>, _>("route_revision")? != route.revision
            || row.try_get::<String, _>("native_target")? != route.target.to_string()
        {
            return Err("original frozen social route changed".into());
        }
    } else {
        let native = route.target.to_string();
        let at = (route.stage.as_str(), route.entry.as_str(), route.window);
        let recipient = route.private_stage.as_deref();
        follows(conn, exec, id, at, recipient, &native, route.revision).await?;
        if let Some(event) = source {
            sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
                .bind(exec)
                .bind(event)
                .execute(&mut *conn)
                .await?;
        }
        if let Err(error) = prepare(conn, exec, id, actor, &route, limits).await {
            if !error.is::<content::UnavailableVersion>() {
                return Err(error);
            }
            // The immutable attachment is rejected during planning, before any
            // child is created or dispatched. Return a paired, terminal refusal.
            sqlx::query("UPDATE operations SET state='failed',result=? WHERE namespace=? AND operation_id=? AND state='intent'").bind(json!({"error":"attachment_version_unavailable"}).to_string()).bind(exec).bind(id).execute(&mut *conn).await?;
            return Ok(json!({"receipt":effects::receipt(conn,exec,id).await?}));
        }
    }
    let part=sqlx::query("SELECT ordinal,child,wire_action,params FROM social_parts WHERE namespace=? AND operation_id=? AND state='prepared' ORDER BY ordinal LIMIT 1")
        .bind(exec).bind(id).fetch_optional(&mut *conn).await?;
    if let Some(row) = part {
        let ordinal: i64 = row.try_get("ordinal")?;
        let child: String = row.try_get("child")?;
        sqlx::query("UPDATE social_parts SET state='dispatched',session=? WHERE namespace=? AND operation_id=? AND ordinal=?")
            .bind(session.map(|n|n as i64)).bind(exec).bind(id).bind(ordinal).execute(&mut *conn).await?;
        sqlx::query("UPDATE operations SET state='dispatched' WHERE namespace=? AND operation_id=? AND state='intent'").bind(exec).bind(&child).execute(&mut *conn).await?;
        Ok(
            json!({"dispatch":true,"ordinal":ordinal,"child":child,"stage":route.stage,"action":row.try_get::<String,_>("wire_action")?,"params":content::wire(serde_json::from_str(row.try_get("params")?)?)}),
        )
    } else {
        aggregate(conn, exec, id).await?;
        Ok(json!({"receipt":inspect(conn,exec,id,actor).await?}))
    }
}

const NO_LIBRARY: &str = "sticker_library_unavailable";

/// What became of the picture a send asked for, apart from its text: accepted until its own send
/// has an outcome. None when the send asked for none, or was erased.
pub(crate) async fn sticker(
    conn: &mut SqliteConnection,
    exec: &str,
    id: &str,
) -> Result<Option<Value>> {
    let asked: Option<(Option<String>, Option<String>, Option<String>)> = sqlx::query_as(
        "SELECT i.state,i.delivery,i.error FROM operations o
         LEFT JOIN social_images i ON i.namespace=o.namespace AND i.operation_id=o.operation_id
         WHERE o.namespace=? AND o.operation_id=? AND json_valid(o.payload)
           AND (json_type(o.payload,'$.sticker')='object' OR json_type(o.payload,'$.emoji')='object')",
    )
    .bind(exec)
    .bind(id)
    .fetch_optional(conn)
    .await?;
    let Some((state, delivery, error)) = asked else {
        return Ok(None);
    };
    let mut view = match state.as_deref() {
        None => json!({"status":"failed","error":NO_LIBRARY}),
        Some("erased") => return Ok(None),
        Some("confirmed") => json!({"status":"succeeded"}),
        Some(done @ ("failed" | "unknown")) => json!({"status":done}),
        Some(_) => json!({"status":"accepted"}),
    };
    if let Some(delivery) = delivery {
        view["operation_id"] = json!(delivery);
    }
    if let Some(error) = error {
        view["error"] = json!(error);
    }
    Ok(Some(view))
}

pub async fn aggregate(conn: &mut SqliteConnection, exec: &str, id: &str) -> Result<()> {
    let states: Vec<String> = sqlx::query_scalar(
        "SELECT state FROM social_parts WHERE namespace=? AND operation_id=? ORDER BY ordinal",
    )
    .bind(exec)
    .bind(id)
    .fetch_all(&mut *conn)
    .await?;
    let state = if states.iter().any(|s| s == "unknown") {
        "unknown"
    } else if states.iter().any(|s| s == "failed") {
        "failed"
    } else if states.iter().all(|s| s == "confirmed") {
        "confirmed"
    } else {
        // A later positive ACK resolves only its own original part. Remaining ordinals
        // can be claimed by a fresh authorized caller; no network call occurs here.
        // One that was stopped stays so.
        sqlx::query("UPDATE operations SET state='dispatched',result=NULL WHERE namespace=? AND operation_id=? AND state='unknown'
             AND json_extract(result,'$.error') IS NOT ?")
            .bind(exec).bind(id).bind(STOPPED).execute(conn).await?;
        return Ok(());
    };
    conclude(conn, exec, id, &states, state).await
}

/// What a send says that ended between two of its parts.
pub(crate) const STOPPED: &str = "delivery_uncertain";

/// Ends a send of which something arrived and the rest may not go any more, as upstream's `stop_sequence`: the parts
/// that did not leave stay as they were prepared, and the same call never sends them. False when it is not such a send.
pub(super) async fn stop(
    conn: &mut SqliteConnection,
    exec: &str,
    id: &str,
    actor: &str,
) -> Result<Value> {
    effects::authorize(conn, exec, actor, true).await?;
    let states: Vec<String> = sqlx::query_scalar(
        "SELECT p.state FROM social_parts p JOIN operations o ON o.namespace=p.namespace AND o.operation_id=p.operation_id
         WHERE p.namespace=? AND p.operation_id=? AND o.state='dispatched' ORDER BY p.ordinal",
    )
    .bind(exec)
    .bind(id)
    .fetch_all(&mut *conn)
    .await?;
    let has = |state: &str| states.iter().any(|part| part == state);
    if !has("confirmed")
        || !has("prepared")
        || !states
            .iter()
            .all(|part| matches!(part.as_str(), "confirmed" | "prepared"))
    {
        return Ok(json!(false));
    }
    conclude(conn, exec, id, &states, "unknown").await?;
    sqlx::query(
        "UPDATE operations SET result=json_set(result,'$.error',?) WHERE namespace=? AND operation_id=?",
    )
    .bind(STOPPED)
    .bind(exec)
    .bind(id)
    .execute(conn)
    .await?;
    Ok(json!(true))
}

/// The send's own result, once none of its parts will change it.
async fn conclude(
    conn: &mut SqliteConnection,
    exec: &str,
    id: &str,
    states: &[String],
    state: &str,
) -> Result<()> {
    let image: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM social_images WHERE namespace=? AND operation_id=?)",
    )
    .bind(exec)
    .bind(id)
    .fetch_one(&mut *conn)
    .await?;
    let rows=sqlx::query("SELECT p.ordinal,p.child,p.state,p.locator,o.id AS outbound_id,o.echo_event,d.event AS event_id FROM social_parts p LEFT JOIN social_outbound o ON o.namespace=p.namespace AND o.child=p.child LEFT JOIN personal_live_deliveries d ON d.id=o.id WHERE p.namespace=? AND p.operation_id=? ORDER BY p.ordinal")
        .bind(exec).bind(id).fetch_all(&mut *conn).await?;
    let deliveries:Vec<_>=rows.iter().map(|r|json!({"ordinal":r.get::<i64,_>("ordinal"),"child":r.get::<String,_>("child"),"state":r.get::<String,_>("state"),
        "locator":r.get::<Option<String>,_>("locator"),"outbound_id":r.get::<Option<i64>,_>("outbound_id"),"echo_event":r.get::<Option<i64>,_>("echo_event"),"event_id":r.get::<Option<i64>,_>("event_id")})).collect();
    let mut result = json!({"parts":states,"deliveries":deliveries,"public_delivery_confirmed":!states.is_empty() && states.iter().all(|s|s=="confirmed"),"image_intent_accepted":image,"image_delivered":false});
    if let Some(sticker) = sticker(conn, exec, id).await? {
        result["sticker"] = sticker;
    }
    let sent: Vec<(bool, String)> = sqlx::query_as(
        "SELECT state='confirmed',params FROM social_parts WHERE namespace=? AND operation_id=? ORDER BY ordinal",
    )
    .bind(exec)
    .bind(id)
    .fetch_all(&mut *conn)
    .await?;
    let sent = sent
        .into_iter()
        .map(|(arrived, params)| Ok((arrived, serde_json::from_str(&params)?)))
        .collect::<Result<Vec<(bool, Value)>>>()?;
    let (accounts, unknown) = content::mentioned(&sent);
    for (field, found) in [
        ("mentioned_accounts", accounts),
        ("unresolved_mentions", unknown),
    ] {
        if !found.is_empty() {
            result[field] = json!(found);
        }
    }
    sqlx::query("UPDATE operations SET state=?,result=? WHERE namespace=? AND operation_id=?")
        .bind(state)
        .bind(result.to_string())
        .bind(exec)
        .bind(id)
        .execute(conn)
        .await?;
    Ok(())
}

pub async fn settle(
    conn: &mut SqliteConnection,
    exec: &str,
    id: &str,
    ordinal: i64,
    reply: Option<&Value>,
) -> Result<Value> {
    let row=sqlx::query("SELECT part.child,part.params,part.wire_action,part.state,part.locator,p.stage,p.entry,p.actor,x.source FROM social_parts part JOIN social_plans p USING(namespace,operation_id)
        JOIN executions x ON x.id=p.namespace WHERE p.namespace=? AND p.operation_id=? AND part.ordinal=?")
        .bind(exec).bind(id).bind(ordinal).fetch_one(&mut *conn).await?;
    let prior: String = row.try_get("state")?;
    let file = row
        .try_get::<String, _>("wire_action")?
        .starts_with("upload_");
    // Upstream's `parse_onebot_send_receipt`: a message sent may be numbered by `id` alone.
    let reported_locator = reply
        .and_then(|v| {
            let data = &v["data"];
            crate::gateway::qq::native_id(if file || data.get("message_id").is_some() {
                &data["message_id"]
            } else {
                &data["id"]
            })
        })
        .map(|number| number.trim().to_owned())
        .filter(|number| !number.is_empty());
    let state = match reply {
        Some(v)
            if v["status"] == "ok" && v["retcode"] == 0 && (file || reported_locator.is_some()) =>
        {
            "confirmed"
        }
        Some(v) if v["status"] == "failed" && v["retcode"].as_i64().is_some_and(|n| n != 0) => {
            "failed"
        }
        _ => "unknown",
    };
    let collision:bool=sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM social_outbound WHERE stage=? AND entry=? AND locator=? AND (namespace!=? OR child!=?))")
        .bind(row.try_get::<String,_>("stage")?).bind(row.try_get::<String,_>("entry")?).bind(&reported_locator)
        .bind(exec).bind(row.try_get::<String,_>("child")?).fetch_one(&mut *conn).await?;
    let state = if collision { "unknown" } else { state };
    let locator = if state == "confirmed" {
        reported_locator.clone()
    } else {
        None
    };
    if !matches!(prior.as_str(), "dispatched" | "unknown") {
        if state == "unknown"
            || (prior == state && row.try_get::<Option<String>, _>("locator")? == locator)
        {
            return Ok(json!({"status":prior,"ordinal":ordinal}));
        }
        return Err("physical receipt conflicts with original terminal result".into());
    }
    let child: String = row.try_get("child")?;
    let stage: String = row.try_get("stage")?;
    let entry: String = row.try_get("entry")?;
    let gone = crate::privacy::source::product_erased(conn, exec, row.try_get("source")?).await?;
    let kept = gone && sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT 1 FROM kept_in_flight k JOIN social_parts p USING(namespace,child)
              WHERE k.namespace=? AND k.child=? AND p.params!='{}')",
    )
    .bind(exec)
    .bind(&child)
    .fetch_one(&mut *conn)
    .await?;
    let erased = gone && !kept;
    let echoes:Vec<i64>=sqlx::query_scalar("SELECT e.id FROM event_locators l JOIN events e ON e.id=l.event_id
      WHERE l.receiver=? AND l.native_id=? AND e.entry_id=? AND json_extract(e.envelope,'$.kind')='echo' ORDER BY e.id LIMIT 2")
      .bind(&stage).bind(&locator).bind(&entry).fetch_all(&mut *conn).await?;
    let echo = match echoes.as_slice() {
        [one] => Some(*one),
        _ => None,
    };
    if state == "confirmed" {
        // A group file has no message ID; the file_id its upload returned is what a quote names.
        let file_id = reply
            .filter(|_| file)
            .and_then(|v| v["data"]["file_id"].as_str());
        let body = if erased {
            "{}".to_owned()
        } else {
            let mut body =
                crate::host::stickers::labelled(conn, exec, id, row.try_get("params")?).await?;
            crate::commands::secrets::kept(&mut body);
            body.to_string()
        };
        sqlx::query("INSERT INTO social_outbound(stage,entry,locator,namespace,child,original_actor,body,echo_event,observed_at,file_id) VALUES(?,?,?,?,?,?,?,?,CAST(unixepoch('subsec')*1000 AS INTEGER),?)")
            .bind(&stage).bind(&entry).bind(&locator).bind(exec).bind(&child).bind(row.try_get::<String,_>("actor")?)
            .bind(body).bind(echo).bind(file_id).execute(&mut *conn).await?;
        if kept {
            sqlx::query("INSERT INTO kept_after_forget(outbound) SELECT id FROM social_outbound WHERE namespace=? AND child=?")
                .bind(exec)
                .bind(&child)
                .execute(&mut *conn)
                .await?;
        }
    }
    if erased && let Some(echo) = echo {
        sqlx::query("UPDATE events SET envelope='{}',mentions='[]' WHERE id=?")
            .bind(echo)
            .execute(&mut *conn)
            .await?;
    }
    sqlx::query("UPDATE social_parts SET state=?,locator=?,confirmed_event=?,error=? WHERE namespace=? AND operation_id=? AND ordinal=?")
        .bind(state).bind(&locator).bind(echo).bind(collision.then_some("locator_collision")).bind(exec).bind(id).bind(ordinal).execute(&mut *conn).await?;
    let receipt = json!({"status":state,"locator":locator,"ordinal":ordinal});
    sqlx::query("UPDATE operations SET state=?,result=? WHERE namespace=? AND operation_id=?")
        .bind(state)
        .bind(receipt.to_string())
        .bind(exec)
        .bind(&child)
        .execute(&mut *conn)
        .await?;
    sqlx::query("INSERT INTO social_part_receipts(namespace,child,state,locator) VALUES(?,?,?,?) ON CONFLICT(namespace,child,state) DO NOTHING").bind(exec).bind(&child).bind(state).bind(&reported_locator).execute(&mut *conn).await?;
    aggregate(conn, exec, id).await?;
    Ok(receipt)
}

pub async fn recover(conn: &mut SqliteConnection) -> Result<()> {
    let mut tx = sqlx::Connection::begin(conn).await?;
    let outstanding: Vec<(String, String, i64)> = sqlx::query_as(
        "SELECT namespace,operation_id,ordinal FROM social_parts WHERE state='dispatched'",
    )
    .fetch_all(&mut *tx)
    .await?;
    for (exec, id, ordinal) in outstanding {
        settle(&mut tx, &exec, &id, ordinal, None).await?;
    }
    sqlx::query("UPDATE social_recalls SET state='unknown' WHERE state='dispatched'")
        .execute(&mut *tx)
        .await?;
    let recalls: Vec<(String,String,String)> = sqlx::query_as("SELECT DISTINCT r.namespace,r.child,r.state FROM social_recalls r JOIN model_recalls m ON m.original_execution=r.namespace AND m.child=r.child JOIN operations o ON o.namespace=m.execution AND o.operation_id=m.operation WHERE o.state IN ('dispatched','unknown')")
        .fetch_all(&mut *tx).await?;
    for (execution, child, state) in recalls {
        super::recall::settle(&mut tx, &execution, &child, &state).await?;
    }
    tx.commit().await?;
    Ok(())
}

/// Notes which messages on their way a forget leaves, before it erases anything (upstream `content_sources_retained`): the
/// turn's own message, whoever it acts for, its conversation, the recipient and the message answered all have to remain.
/// `events` are the messages the forget erases.
pub(crate) async fn keep_in_flight(
    conn: &mut SqliteConnection,
    family: &str,
    events: &str,
) -> Result<()> {
    let parts = sqlx::query(
        "WITH family(id) AS (SELECT value FROM json_each(?1)), gone(id) AS (SELECT value FROM json_each(?2)),
          theirs(id) AS (SELECT d.id FROM entries d JOIN assignments a ON a.id=d.actor_stage
           WHERE d.scope='private' AND a.original_person IN(SELECT id FROM family))
         SELECT part.namespace,part.child,x.source,
          NOT (p.entry IN(SELECT id FROM theirs) OR p.actor IN(SELECT id FROM family)
           OR coalesce(x.original_actor,'') IN(SELECT id FROM family) OR coalesce(x.source,0) IN(SELECT id FROM gone)
           OR coalesce(json_extract(part.params,'$.answers'),0) IN(SELECT id FROM gone)
           OR EXISTS(SELECT 1 FROM main_turns t WHERE t.execution=x.id AND t.conversation IN(SELECT id FROM theirs))
           OR EXISTS(SELECT 1 FROM json_each(part.params,'$.message') m JOIN event_locators l
             ON l.receiver=p.stage AND l.native_id=CAST(json_extract(m.value,'$.data.id') AS TEXT)
             WHERE json_extract(m.value,'$.type')='reply' AND l.event_id IN(SELECT id FROM gone))) AS retained
         FROM social_parts part JOIN social_plans p USING(namespace,operation_id) JOIN executions x ON x.id=p.namespace
         WHERE part.state IN('dispatched','unknown') AND part.params!='{}'",
    )
    .bind(family)
    .bind(events)
    .fetch_all(&mut *conn)
    .await?;
    for part in parts {
        let exec: &str = part.try_get("namespace")?;
        let statement = if !part.try_get::<bool, _>("retained")? {
            "DELETE FROM kept_in_flight WHERE namespace=? AND child=?"
        } else if crate::privacy::source::product_erased(conn, exec, part.try_get("source")?)
            .await?
        {
            continue;
        } else {
            "INSERT OR IGNORE INTO kept_in_flight(namespace,child) VALUES(?,?)"
        };
        sqlx::query(statement)
            .bind(exec)
            .bind(part.try_get::<&str, _>("child")?)
            .execute(&mut *conn)
            .await?;
    }
    Ok(())
}

/// Take away what was sent because of this message, with the message itself when Yuki said it. When a person is
/// forgotten (`family`), what she said in a conversation that is not theirs is hers and stays: upstream deletes only
/// `_privacy_owned_events`, and clears the cause and the reply of the rest.
pub async fn erase(conn: &mut SqliteConnection, event: i64, family: Option<&str>) -> Result<()> {
    sqlx::query("DELETE FROM qq_social_names WHERE source=?")
        .bind(event)
        .execute(&mut *conn)
        .await?;
    let affected:Vec<String>=sqlx::query_scalar("SELECT id FROM executions WHERE source=?1 OR id IN(SELECT execution FROM main_dependencies WHERE event=?1)").bind(event).fetch_all(&mut *conn).await?;
    for exec in affected {
        if let Some(family) = family {
            sqlx::query(
                "INSERT OR IGNORE INTO kept_after_forget(outbound)
                 SELECT o.id FROM social_outbound o JOIN entries d ON d.id=o.entry LEFT JOIN assignments a ON a.id=d.actor_stage
                 WHERE o.namespace=?1 AND o.body!='{}'
                  AND NOT (d.scope='private' AND a.original_person IN(SELECT value FROM json_each(?2)))",
            )
            .bind(&exec)
            .bind(family)
            .execute(&mut *conn)
            .await?;
        } else {
            sqlx::query("DELETE FROM kept_after_forget WHERE outbound IN(SELECT id FROM social_outbound WHERE namespace=?)")
                .bind(&exec)
                .execute(&mut *conn)
                .await?;
            sqlx::query("DELETE FROM kept_in_flight WHERE namespace=?")
                .bind(&exec)
                .execute(&mut *conn)
                .await?;
        }
        for statement in [
            "UPDATE social_parts SET params='{}' WHERE namespace=?1 AND child NOT IN(
              SELECT o.child FROM kept_after_forget k JOIN social_outbound o ON o.id=k.outbound WHERE o.namespace=?1
              UNION SELECT child FROM kept_in_flight WHERE namespace=?1)",
            "UPDATE events SET envelope='{}',mentions='[]' WHERE id IN(SELECT echo_event FROM social_outbound
              WHERE namespace=?1 AND id NOT IN(SELECT outbound FROM kept_after_forget))",
            "UPDATE social_outbound SET body='{}' WHERE namespace=?1 AND id NOT IN(SELECT outbound FROM kept_after_forget)",
            "UPDATE social_images SET goal='',emotion='',state='erased' WHERE namespace=?1",
            "DELETE FROM social_media_bindings WHERE execution=?1",
        ] {
            sqlx::query(statement)
                .bind(&exec)
                .execute(&mut *conn)
                .await?;
        }
    }
    // Yuki's own message in a conversation that goes, whatever made her write it.
    let own: Vec<(i64, String, String)> = sqlx::query_as(
        "SELECT o.id,o.namespace,o.child FROM personal_deliveries d JOIN social_outbound o ON o.id=d.outbound WHERE d.event=?1",
    )
    .bind(event)
    .fetch_all(&mut *conn)
    .await?;
    for (id, exec, child) in own {
        sqlx::query("DELETE FROM kept_after_forget WHERE outbound=?")
            .bind(id)
            .execute(&mut *conn)
            .await?;
        sqlx::query("UPDATE social_outbound SET body='{}' WHERE id=? AND body!='{}'")
            .bind(id)
            .execute(&mut *conn)
            .await?;
        sqlx::query("UPDATE social_parts SET params='{}' WHERE namespace=? AND child=?")
            .bind(exec)
            .bind(child)
            .execute(&mut *conn)
            .await?;
    }
    Ok(())
}

/// What Yuki said in answer to a message this forget erased answers nothing any more: the sent message, its planned
/// part and its echo alike.
pub(crate) async fn unanswer(conn: &mut SqliteConnection, watermark: i64) -> Result<()> {
    let answers: Vec<(i64, String, String, Option<i64>)> = sqlx::query_as(
        "SELECT o.id,o.namespace,o.child,o.echo_event FROM social_outbound o WHERE instr(o.body,'reply')>0 AND EXISTS(
           SELECT 1 FROM json_each(o.body,'$.message') part
           JOIN event_locators l ON l.receiver=o.stage AND l.native_id=CAST(json_extract(part.value,'$.data.id') AS TEXT)
           JOIN invalidated_sources i ON i.source=l.event_id AND i.watermark=?
           WHERE json_extract(part.value,'$.type')='reply')",
    )
    .bind(watermark)
    .fetch_all(&mut *conn)
    .await?;
    for (id, exec, child, echo) in answers {
        sqlx::query(
            "UPDATE social_outbound SET body=json_set(body,'$.message',json((SELECT json_group_array(json(value))
              FROM json_each(social_outbound.body,'$.message') WHERE json_extract(value,'$.type')!='reply'))) WHERE id=?",
        )
        .bind(id)
        .execute(&mut *conn)
        .await?;
        sqlx::query(
            "UPDATE social_parts SET params=json_set(params,'$.message',json((SELECT json_group_array(json(value))
              FROM json_each(social_parts.params,'$.message') WHERE json_extract(value,'$.type')!='reply')))
             WHERE namespace=? AND child=? AND json_type(params,'$.message')='array'",
        )
        .bind(exec)
        .bind(child)
        .execute(&mut *conn)
        .await?;
        sqlx::query(
            "UPDATE events SET envelope=json_set(envelope,'$.segments',json((SELECT json_group_array(json(value))
              FROM json_each(events.envelope,'$.segments') WHERE json_extract(value,'$.type')!='reply')))
             WHERE id=? AND json_type(envelope,'$.segments')='array'",
        )
        .bind(echo)
        .execute(&mut *conn)
        .await?;
    }
    Ok(())
}

/// Upstream starts a conversation anew at a forget when it held a message of the person's or one that names them, or
/// when a turn of it had read one with a tool. What Yuki said there before is found by read_chat only.
pub(crate) async fn withdraw_kept(conn: &mut SqliteConnection, watermark: i64) -> Result<()> {
    sqlx::query(
        "WITH gone(event) AS (SELECT source FROM invalidated_sources WHERE watermark=?1
           UNION SELECT event FROM mention_cleanups WHERE watermark=?1),
          anew(entry) AS (SELECT e.entry_id FROM gone g JOIN events e ON e.id=g.event WHERE e.entry_id IS NOT NULL
           UNION SELECT t.conversation FROM gone g JOIN history_public_rows r ON r.event=g.event JOIN main_turns t ON t.execution=r.execution)
         UPDATE kept_after_forget SET shown=0 WHERE shown AND outbound IN(
          SELECT o.id FROM social_outbound o WHERE o.entry IN(SELECT entry FROM anew))",
    )
    .bind(watermark)
    .execute(conn)
    .await?;
    Ok(())
}
