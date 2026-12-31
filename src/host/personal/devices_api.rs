//! Connector wire 5 and personal computer routes. All network I/O is outside
//! the writer. Each callback is fenced by its current credential and generation.
use super::{
    Command,
    credentials::{self, Principal, Purpose},
    http, receipts,
    selection::Selection,
    snowluma_display,
};
use crate::{Result, identity::new_id, store::Store};
use axum::{
    Json, Router,
    extract::{
        Path, Query, State,
        ws::{Message, WebSocket, WebSocketUpgrade},
    },
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::{
    collections::{BTreeMap, BTreeSet},
    sync::{LazyLock, Mutex},
    time::Duration,
};
use tokio::{
    sync::{mpsc, oneshot},
    time::timeout,
};

pub(super) fn router() -> Router<Store> {
    Router::new()
        .route("/agents/v1/connect", get(connect))
        .route("/agents/v1/devices", get(devices))
        .route("/agents/v1/devices/{device_id}", get(status))
        .route("/agents/v1/instances/{instance_id}/sessions", get(sessions))
        .route("/agents/v1/operations", get(operations))
        .route("/agents/v1/operations/{operation_id}", get(operation))
        .route("/agents/v1/terminals", get(terminals))
        .route("/agents/v1/terminals/{run_id}", get(terminal))
        .route("/agents/v1/terminals/{run_id}/control", post(cancel))
        .route(
            "/agents/v1/terminals/{run_id}/controls/{request_id}",
            get(control_receipt),
        )
        .route("/client/v1/computer", get(computer))
        .route("/client/v1/computer/control", post(control))
        .route("/client/v1/computer/wake", post(wake))
        .route("/client/v1/computer/sleep", post(sleep))
        .route("/client/v1/computer/snapshots", post(snapshot))
        .route("/client/v1/computer/restore", post(restore))
        .route("/client/v1/computer/display-tickets", post(ticket))
        .route(
            "/client/v1/computer/snowluma/display-tickets",
            post(qq_ticket),
        )
        .route("/client/v1/computer/display", get(display))
        .route("/client/v1/computer/files", get(files))
        .route("/client/v1/computer/files/content", get(content))
}

fn text(v: &Value) -> Result<&str> {
    v.as_str()
        .filter(|s| !s.trim().is_empty() && s.len() <= 256)
        .ok_or_else(|| "validation_error".into())
}
fn fields(value: &Value, names: &[&str]) -> Value {
    let mut result = json!({});
    for name in names {
        if let Some(v) = value.get(*name) {
            result[*name] = v.clone();
        }
    }
    result
}

pub enum Action {
    Connect(String, Value),
    Frame(String, Value),
    Remember(String, String, Value),
    Cancel(String, String),
    Reserve(String, Value),
    Finish(String, String, Value),
}

pub(super) async fn apply(
    db: &mut SqliteConnection,
    who: &Principal,
    purpose: Purpose,
    a: &Action,
) -> Result<Value> {
    match a {
        Action::Connect(connection, hello) if purpose == Purpose::Connector => {
            if hello["type"] != "hello"
                || hello["protocol_version"] != 5
                || hello
                    .get("device_id")
                    .is_some_and(|id| id.as_str() != Some(who.device.as_str()))
            {
                return Err("unsupported_connector_protocol".into());
            }
            sqlx::query("INSERT INTO agent_links VALUES(?,1,'{}',?) ON CONFLICT(device) DO UPDATE SET epoch=epoch+1,connection=excluded.connection")
                .bind(&who.device).bind(connection).execute(&mut *db).await?;
            catalog(db, &who.device, hello).await
        }
        Action::Frame(connection, v) if purpose == Purpose::Connector => {
            let active: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM agent_links WHERE device=? AND connection=?)",
            )
            .bind(&who.device)
            .bind(connection)
            .fetch_one(&mut *db)
            .await?;
            if !active {
                return Err("unauthenticated".into());
            }
            if v["type"] == "catalog" {
                return catalog(db, &who.device, v).await;
            }
            record_event(db, who, v).await
        }
        Action::Remember(connection, instance, v) if purpose == Purpose::Chat => {
            let owner = link(db, who, instance, true).await?;
            if owner["connection"] != connection.as_str() {
                return Err("not_found".into());
            }
            let mut items = vec![];
            for session in v
                .as_array()
                .filter(|rows| rows.len() <= 512)
                .ok_or("invalid sessions")?
            {
                let id = new_id(db).await?;
                let id:String=sqlx::query_scalar("INSERT INTO agent_sessions VALUES(?,?,?,?) ON CONFLICT(instance,owner,native) DO UPDATE SET native=excluded.native RETURNING id")
                    .bind(id).bind(instance).bind(&who.request_person).bind(text(&session["id"])?).fetch_one(&mut *db).await?;
                let mut item = fields(session, &["title", "label", "status", "cwd"]);
                item["id"] = json!(id);
                items.push(item);
            }
            Ok(json!(items))
        }
        Action::Cancel(run, request) if purpose == Purpose::Chat => {
            let launch = original_run(db, who, run).await?;
            let inserted = sqlx::query("INSERT OR IGNORE INTO agent_cancellations VALUES(?,?,?,?)")
                .bind(&who.owner)
                .bind(request)
                .bind(text(&launch["device_id"])?)
                .bind(run)
                .execute(&mut *db)
                .await?;
            if inserted.rows_affected() == 0 {
                sqlx::query("SELECT 1 FROM agent_cancellations WHERE owner=? AND request=? AND run=? AND device=?")
                    .bind(&who.owner).bind(request).bind(run).bind(text(&launch["device_id"])?)
                    .fetch_optional(db).await?.ok_or("request_conflict")?;
            }
            Ok(json!({"dispatch":inserted.rows_affected()==1}))
        }
        Action::Reserve(kind, body) if purpose == Purpose::Chat && who.admin => {
            reserve(db, who, kind, body).await
        }
        Action::Finish(op, digest, outcome) if purpose == Purpose::Chat && who.admin => {
            let saved:String=sqlx::query_scalar("UPDATE personal_receipts SET result=CASE WHEN result='{}' THEN ? ELSE result END
                WHERE owner=? AND scope=? AND operation=? AND digest=? AND class LIKE 'client.computer.%' RETURNING result")
                .bind(outcome.to_string()).bind(&who.request_person).bind(who.request_scope()).bind(op).bind(digest)
                .fetch_optional(db).await?.ok_or("request_conflict")?;
            Ok(serde_json::from_str(&saved)?)
        }
        _ => Err("forbidden".into()),
    }
}

async fn catalog(db: &mut SqliteConnection, device: &str, v: &Value) -> Result<Value> {
    let instances = v["instances"]
        .as_array()
        .filter(|s| s.len() <= 512)
        .ok_or("invalid_connector_catalog")?;
    let capabilities = v
        .get("device_capabilities")
        .cloned()
        .unwrap_or_else(|| json!({}));
    if !capabilities.is_object() {
        return Err("invalid_connector_catalog".into());
    }
    let epoch: i64 =
        sqlx::query_scalar("UPDATE agent_links SET capabilities=? WHERE device=? RETURNING epoch")
            .bind(capabilities.to_string())
            .bind(device)
            .fetch_one(&mut *db)
            .await?;
    sqlx::query("UPDATE agent_instances SET removed=1 WHERE device=?")
        .bind(device)
        .execute(&mut *db)
        .await?;
    let mut seen = BTreeSet::new();
    for instance in instances {
        let local = text(&instance["id"])?;
        if !seen.insert(local) {
            return Err("invalid_connector_catalog".into());
        }
        let mut public = fields(
            instance,
            &["label", "driver", "status", "capabilities", "error_type"],
        );
        if public["label"].is_null() {
            public["label"] = json!(local);
        }
        if !public["label"].is_string()
            || !public["driver"].is_string()
            || public
                .get("capabilities")
                .is_some_and(|v| !v.as_array().is_some_and(|a| a.iter().all(Value::is_string)))
        {
            return Err("invalid_connector_catalog".into());
        }
        let id = new_id(db).await?;
        sqlx::query("INSERT INTO agent_instances(id,device,local_id,catalog,epoch) VALUES(?,?,?,?,?)
            ON CONFLICT(device,local_id) DO UPDATE SET catalog=excluded.catalog,epoch=excluded.epoch,removed=0")
            .bind(id).bind(device).bind(local).bind(public.to_string()).bind(epoch).execute(&mut *db).await?;
    }
    Ok(json!({"type":"catalog_ack"}))
}

async fn principal(store: &Store, h: &HeaderMap, purpose: Purpose) -> Result<Principal> {
    let mut db = store.readers().begin().await?;
    authorize(&mut db, h, purpose).await
}

async fn authorize(
    db: &mut SqliteConnection,
    h: &HeaderMap,
    purpose: Purpose,
) -> Result<Principal> {
    super::selection::authenticate(
        db,
        &http::bearer(h)?,
        purpose,
        &Selection::headers(h)?,
        false,
    )
    .await
}

async fn chat(store: &Store, h: &HeaderMap) -> Result<Principal> {
    principal(store, h, Purpose::Chat).await
}
async fn admin(store: &Store, h: &HeaderMap) -> Result<Principal> {
    let who = chat(store, h).await?;
    if !who.admin {
        return Err("forbidden".into());
    }
    Ok(who)
}

pub(super) type Call = (Value, oneshot::Sender<Value>);
static LINKS: LazyLock<Mutex<BTreeMap<String, mpsc::Sender<Call>>>> =
    LazyLock::new(Default::default);
pub(in crate::host) fn online(connection: &str) -> bool {
    LINKS.lock().unwrap().contains_key(connection)
}
/// Where commands for an open connection go. The caller has proven whose computer it is.
pub(super) fn sender(connection: &str) -> Option<mpsc::Sender<Call>> {
    LINKS.lock().unwrap().get(connection).cloned()
}

async fn connect(State(store): State<Store>, h: HeaderMap, ws: WebSocketUpgrade) -> Response {
    let Ok(who) = principal(&store, &h, Purpose::Connector).await else {
        return StatusCode::UNAUTHORIZED.into_response();
    };
    ws.max_message_size(1 << 20)
        .on_upgrade(move |socket| async move {
            let Ok(link) = credentials::random::<32>() else {
                return;
            };
            let _ = serve(socket, &store, &h, &who.device, &link).await;
            LINKS.lock().unwrap().remove(&link);
        })
}
async fn connected(store: &Store, h: &HeaderMap, device: &str, link: &str) -> Result<()> {
    let who = principal(store, h, Purpose::Connector).await?;
    let mut db = store.readers().acquire().await?;
    sqlx::query("SELECT 1 FROM agent_links WHERE device=? AND connection=?")
        .bind(device)
        .bind(link)
        .fetch_optional(&mut *db)
        .await?
        .ok_or("unauthenticated")?;
    if who.device != device {
        return Err("unauthenticated".into());
    }
    Ok(())
}

async fn serve(
    mut socket: WebSocket,
    s: &Store,
    h: &HeaderMap,
    device: &str,
    link: &str,
) -> Result<()> {
    let Some(Ok(Message::Text(hello))) = timeout(Duration::from_secs(10), socket.recv()).await?
    else {
        return Ok(());
    };
    let (tx, mut rx) = mpsc::channel::<Call>(32);
    let command = Command::Devices(Action::Connect(
        link.to_owned(),
        serde_json::from_str(&hello)?,
    ));
    if http::action(s, h, Purpose::Connector, command)
        .await
        .is_err()
    {
        socket
            .send(Message::Close(Some(axum::extract::ws::CloseFrame {
                code: 1008,
                reason: "unsupported_connector_protocol".into(),
            })))
            .await?;
        return Ok(());
    }
    LINKS.lock().unwrap().insert(link.to_owned(), tx);
    let mut waiting = BTreeMap::<String, oneshot::Sender<Value>>::new();
    let mut tick = tokio::time::interval(Duration::from_secs(2));
    let mut shutdown = s.draining_http.subscribe();
    loop {
        tokio::select! {
            _=shutdown.changed()=>break,
            _=tick.tick()=>{
                connected(s,h,device,link).await?;
                waiting.retain(|_,sender|!sender.is_closed());
            }
            Some((body,tx))=rx.recv()=>{
                connected(s,h,device,link).await?;
                let id=text(&body["id"])?.to_owned();
                if tx.is_closed() || waiting.contains_key(&id) || waiting.len()>=64 {continue}
                waiting.insert(id,tx);
                socket.send(Message::Text(body.to_string().into())).await?;
            }
            frame=socket.recv()=>{
                let Some(message)=frame else {break};
                let raw=match message? {
                    Message::Text(raw)=>raw,
                    Message::Close(_)=>break,
                    Message::Ping(_) | Message::Pong(_)=>continue,
                    _=>return Err("invalid_connector_frame".into())
                };
                let body:Value=serde_json::from_str(&raw)?;
                let reply=match text(&body["type"])?{
                    "ping"=>json!({"type":"pong"}),
                    "response"=>{
                        connected(s,h,device,link).await?;
                        if let Some(tx)=waiting.remove(text(&body["id"])?){
                            let value=if body["result"].is_object(){body["result"].clone()}else{json!({"error":body["error"],"executed":false})};
                            let _=tx.send(value);
                        }
                        continue;
                    }
                    "event"|"terminal_event"|"catalog"=>http::action(s,h,Purpose::Connector,Command::Devices(Action::Frame(link.to_owned(),body))).await?,
                    _=>return Err("invalid_connector_frame".into())
                };
                socket.send(Message::Text(reply.to_string().into())).await?;
            }
        }
    }
    Ok(())
}

async fn link(
    db: &mut SqliteConnection,
    who: &Principal,
    id: &str,
    instance: bool,
) -> Result<Value> {
    let row=sqlx::query("SELECT d.id,l.connection,i.local_id FROM personal_devices d
        JOIN device_origins o ON o.device_id=d.id JOIN persons p ON p.id=o.original_person AND p.enabled
        LEFT JOIN agent_links l ON l.device=d.id LEFT JOIN agent_instances i ON i.device=d.id AND i.id=?1 AND i.removed=0
        WHERE d.purpose='connector' AND d.revoked IS NULL AND coalesce(p.current_root,p.id)=?2
        AND CASE WHEN ?3 THEN i.id=?1 ELSE d.id=?1 END")
        .bind(id).bind(&who.root).bind(instance).fetch_optional(db).await?.ok_or("not_found")?;
    Ok(
        json!({"device":row.get::<String,_>("id"),"local":row.get::<Option<String>,_>("local_id"),
        "connection":row.get::<Option<String>,_>("connection")}),
    )
}

async fn directory(s: &Store, h: &HeaderMap) -> Result<Value> {
    let mut db = s.readers().begin().await?;
    let who = authorize(&mut db, h, Purpose::Chat).await?;
    owned(&mut db, &who.root).await
}

/// A person's paired computers and the agents on them.
pub(super) async fn owned(db: &mut SqliteConnection, root: &str) -> Result<Value> {
    let rows=sqlx::query("SELECT d.id,d.label,l.connection,l.capabilities FROM personal_devices d
        JOIN device_origins o ON o.device_id=d.id JOIN persons p ON p.id=o.original_person AND p.enabled
        LEFT JOIN agent_links l ON l.device=d.id WHERE d.purpose='connector' AND d.revoked IS NULL
        AND coalesce(p.current_root,p.id)=? ORDER BY d.created,d.id")
        .bind(root).fetch_all(&mut *db).await?;
    let mut devices = vec![];
    let mut instances = vec![];
    for row in rows {
        let id = row.get::<&str, _>("id");
        let active = row.get::<Option<&str>, _>("connection").is_some_and(online);
        let mut device = json!({"id":id,"label":row.get::<String,_>("label"),"online":active});
        if active {
            device["device_capabilities"] = serde_json::from_str(row.get("capabilities"))?;
        }
        devices.push(device);
        for entry in sqlx::query("SELECT id,local_id,catalog FROM agent_instances WHERE device=? AND removed=0 ORDER BY local_id")
            .bind(id).fetch_all(&mut *db).await?{
            let mut v:Value=serde_json::from_str(entry.get("catalog"))?;
            v["device_id"]=json!(id);
            v["id"]=json!(entry.get::<String,_>("id"));
            v["local_id"]=json!(entry.get::<String,_>("local_id"));
            v["online"]=json!(active && v["status"]!="unavailable");
            instances.push(v);
        }
    }
    Ok(
        json!({"devices":devices,"instances":instances,"min_connector_protocol":5,"connector_protocol":5}),
    )
}
async fn devices(State(s): State<Store>, h: HeaderMap) -> Response {
    http::reply(directory(&s, &h).await, false)
}

async fn authorized_link(s: &Store, h: &HeaderMap, id: &str, instance: bool) -> Result<Value> {
    let mut db = s.readers().begin().await?;
    let who = authorize(&mut db, h, Purpose::Chat).await?;
    let mut binding = link(&mut db, &who, id, instance).await?;
    binding["owner"] = json!(who.root);
    Ok(binding)
}

async fn ask(
    s: &Store,
    h: &HeaderMap,
    id: &str,
    instance: bool,
    mut body: Value,
) -> Result<(Value, String)> {
    let binding = authorized_link(s, h, id, instance).await?;
    let connection = binding["connection"].as_str().unwrap_or_default();
    if instance {
        body["instance_id"] = binding["local"].clone();
    }
    if body.get("id").is_none() {
        body["id"] = json!(credentials::random::<24>()?);
    }
    body["type"] = json!("command");
    let sender = LINKS.lock().unwrap().get(connection).cloned();
    let (tx, rx) = oneshot::channel();
    let response = if let Some(sender) = sender {
        sender
            .try_send((body, tx))
            .map_err(|_| "plugin_grant_unavailable")?;
        timeout(Duration::from_secs(10), rx)
            .await
            .ok()
            .and_then(std::result::Result::ok)
            .unwrap_or_else(|| json!({"error":"device_offline","uncertain":true}))
    } else {
        json!({"error":"device_offline","executed":false})
    };
    if binding != authorized_link(s, h, id, instance).await? {
        return Err("precondition_failed".into());
    }
    Ok((response, connection.to_owned()))
}
async fn status(State(s): State<Store>, h: HeaderMap, Path(id): Path<String>) -> Response {
    http::reply(
        async {
            let (mut v, _) = ask(
                &s,
                &h,
                &id,
                false,
                json!({"resource":"terminal","action":"status","arguments":{}}),
            )
            .await?;
            v["device_id"] = json!(id);
            Ok(v)
        }
        .await,
        false,
    )
}
#[derive(Default, Deserialize)]
struct Page {
    device_id: Option<String>,
    work_id: Option<String>,
    cursor: Option<String>,
    limit: Option<u32>,
}
impl Page {
    fn count(&self) -> Result<usize> {
        let n = self.limit.unwrap_or(50);
        if !(1..=512).contains(&n) {
            return Err("validation_error".into());
        }
        Ok(n as usize)
    }
    fn offset(&self) -> Result<i64> {
        let offset = self.cursor.as_deref().unwrap_or("0").parse::<i64>()?;
        if offset < 0 {
            return Err("validation_error".into());
        }
        Ok(offset)
    }
}
async fn sessions(
    State(s): State<Store>,
    h: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<Page>,
) -> Response {
    http::reply(
        async {
            let (raw, connection) = ask(
                &s,
                &h,
                &id,
                true,
                json!({"action":"list","arguments":{"cursor":q.cursor}}),
            )
            .await?;
            let mut v = fields(&raw, &["next_cursor", "error", "executed"]);
            if raw.get("sessions").is_some() {
                let cmd = Action::Remember(connection, id.clone(), raw["sessions"].clone());
                v["sessions"] = http::action(&s, &h, Purpose::Chat, Command::Devices(cmd)).await?;
            }
            v["instance_id"] = json!(id);
            Ok(v)
        }
        .await,
        false,
    )
}

// A connector callback is an observation of a pre-existing operation.
// Invented IDs cannot create operations, terminals or grants.
async fn record_event(db: &mut SqliteConnection, who: &Principal, v: &Value) -> Result<Value> {
    let terminal = v["type"] == "terminal_event";
    let operation = text(&v[if terminal { "run_id" } else { "operation_id" }])?;
    let event = text(&v["event_id"])?;
    let kind = v["kind"].as_str().unwrap_or("progress");
    if terminal {
        // A command this Host sent out names its run after its call. A short one ends before that
        // call has settled, so the call itself vouches for the report.
        // Its record still does when the message behind it was forgotten and the arguments are gone.
        let sent: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM host_calls WHERE handle=?1 AND handle=?2 AND method='tool.call' AND state NOT IN('queued','not_dispatched') AND (json_extract(args,'$.device_id')=?3 OR EXISTS(SELECT 1 FROM terminal_work_calls WHERE handle=?1 AND device=?3)))")
            .bind(operation)
            .bind(text(&v["request_id"])?)
            .bind(&who.device)
            .fetch_one(&mut *db)
            .await?;
        if !sent {
            let run = original_run(db, who, operation).await?;
            if run["device_id"] != who.device || run["request_id"] != text(&v["request_id"])? {
                return Err("not_found".into());
            }
        }
    } else {
        let work: String = sqlx::query_scalar(
            "SELECT work FROM personal_native_operations WHERE device=? AND operation=?",
        )
        .bind(&who.device)
        .bind(operation)
        .fetch_optional(&mut *db)
        .await?
        .ok_or("not_found")?;
        crate::work::personal::owner(db, &who.root, &work).await?;
    }
    if kind.len() > 128 || kind.is_empty() {
        return Err("invalid_connector_event".into());
    }
    sqlx::query("INSERT INTO agent_events(device,event_id,operation,terminal,fingerprint,kind) VALUES(?,?,?,?,?,?) ON CONFLICT(device,event_id)
       DO UPDATE SET fingerprint=excluded.fingerprint WHERE fingerprint=excluded.fingerprint RETURNING event_id")
        .bind(&who.device).bind(event).bind(operation).bind(terminal).bind(credentials::hash(&v.to_string())).bind(kind)
        .fetch_optional(&mut *db).await?.ok_or("request_conflict")?;
    if terminal
        && kind == "completed"
        && let Some(exit) = crate::host::terminal_work::Exit::of(operation, &v["result"])
        && exit.run == operation
    {
        // Stored with the report, so it is acknowledged only once the Host has it.
        crate::host::terminal_work::ended(db, &exit, None).await?;
    }
    Ok(json!({"type":"ack","event_id":event}))
}

async fn native(s: &Store, h: &HeaderMap, q: Page, id: Option<String>) -> Result<Value> {
    let mut db = s.readers().begin().await?;
    let who = authorize(&mut db, h, Purpose::Chat).await?;
    let limit = q.count()?;
    let mut items = vec![];
    let mut cursor = if id.is_none() {
        q.cursor.as_deref()
    } else {
        None
    };
    let rows=sqlx::query("SELECT n.device,n.operation,n.work,w.status,d.agent,d.session,
        i.id AS instance,coalesce(c.intent,'prompt') AS action FROM personal_native_operations n
        JOIN work_nodes w ON w.id=n.work JOIN personal_devices dev ON dev.id=n.device AND dev.revoked IS NULL
        JOIN device_origins o ON o.device_id=dev.id JOIN persons p ON p.id=o.original_person AND p.enabled
        LEFT JOIN work_delegations d ON d.work=n.work AND d.device=n.device
        LEFT JOIN agent_instances i ON i.device=n.device AND (i.id=d.agent OR i.local_id=d.agent)
        LEFT JOIN work_native_controls c ON c.work=n.work AND c.key=n.operation
        WHERE coalesce(p.current_root,p.id)=?1 AND (?2 IS NULL OR n.operation=?2)
        ORDER BY n.rowid")
        .bind(&who.root).bind(&id).fetch_all(&mut *db).await?;
    for row in rows {
        let work = row.get::<&str, _>("work");
        if crate::work::personal::owner(&mut db, &who.root, work)
            .await
            .is_err()
        {
            continue;
        }
        let op = row.get::<&str, _>("operation");
        if let Some(mark) = cursor {
            if mark == op {
                cursor = None;
            }
            continue;
        }
        let dev = row.get::<&str, _>("device");
        if q.work_id.as_deref().is_some_and(|f| f != work)
            || q.device_id.as_deref().is_some_and(|f| f != dev)
        {
            continue;
        }
        let state = row.get::<&str, _>("status");
        let pending = !matches!(state, "completed" | "cancelled" | "failed");
        let instance = row
            .get::<Option<&str>, _>("instance")
            .or_else(|| row.get("agent"))
            .unwrap_or(dev);
        let mut item = json!({"operation_id":op,"work_id":work,"action":row.get::<String,_>("action"),
            "instance_id":instance,"status":state,"pending":pending,"session_id":row.get::<Option<String>,_>("session")});
        if id.is_some() {
            let events:Vec<(i64,String)>=sqlx::query_as("SELECT rowid,kind FROM agent_events WHERE device=? AND operation=? AND terminal=0 AND rowid>? ORDER BY rowid LIMIT 256")
                .bind(dev).bind(op).bind(q.offset()?).fetch_all(&mut *db).await?;
            item["events"] = json!(
                events
                    .iter()
                    .map(|(cursor, kind)| json!({"cursor":cursor,"kind":kind}))
                    .collect::<Vec<_>>()
            );
            item["next_cursor"] = json!(events.last().map(|e| e.0).unwrap_or(q.offset()?));
            return Ok(item);
        }
        items.push(item);
        if items.len() > limit {
            break;
        }
    }
    if cursor.is_some() || id.is_some() {
        return Err("not_found".into());
    }
    Ok(page(items, limit, "operation_id"))
}
fn page(mut items: Vec<Value>, limit: usize, key: &str) -> Value {
    let next = if items.len() > limit {
        items.truncate(limit);
        items[limit - 1][key].clone()
    } else {
        Value::Null
    };
    json!({"items":items,"next_cursor":next})
}
async fn operations(State(s): State<Store>, h: HeaderMap, Query(q): Query<Page>) -> Response {
    http::reply(native(&s, &h, q, None).await, false)
}
async fn operation(
    State(s): State<Store>,
    h: HeaderMap,
    Path(id): Path<String>,
    Query(q): Query<Page>,
) -> Response {
    http::reply(native(&s, &h, q, Some(id)).await, false)
}

async fn runs(
    db: &mut SqliteConnection,
    who: &Principal,
    q: &Page,
    id: Option<&str>,
) -> Result<Vec<Value>> {
    if let Some(device) = &q.device_id {
        link(db, who, device, false).await?;
    }
    let rows=sqlx::query("WITH known AS(SELECT t.handle AS request_id,coalesce(t.run,t.handle) AS run,t.device,c.result,c.execution,t.work
          FROM terminal_work_calls t JOIN host_calls c USING(handle)
          WHERE t.device IS NOT NULL AND t.stage IN('sent','bound','ended','unknown') AND c.state NOT IN('queued','not_dispatched')
          AND (t.run IS NOT NULL OR t.stage='unknown' OR t.settled=0)
         UNION ALL SELECT o.request_id,o.run,o.device,o.result,o.execution,x.work_id FROM agent_runs o JOIN executions x ON x.id=o.execution
          WHERE NOT EXISTS(SELECT 1 FROM terminal_work_calls WHERE handle=o.request_id AND stage IS NOT NULL))
        SELECT a.* FROM known a JOIN personal_devices d ON d.id=a.device AND d.revoked IS NULL
        JOIN device_origins o ON o.device_id=d.id JOIN persons p ON p.id=o.original_person AND p.enabled
        WHERE coalesce(p.current_root,p.id)=?1 AND (?2 IS NULL OR a.device=?2) AND (?3 IS NULL OR a.run=?3)
        AND (?4 IS NULL OR a.request_id>?4) ORDER BY a.request_id")
        .bind(&who.root).bind(&q.device_id).bind(id).bind(&q.cursor).fetch_all(&mut *db).await?;
    let mut items = vec![];
    for row in rows {
        let exec = row.get::<&str, _>("execution");
        let device = row.get::<&str, _>("device");
        let args = json!({"device_id":device,"principal":who.root});
        if crate::host::devices::recheck(db, exec, &args)
            .await
            .is_err()
            || crate::host::terminal_work::forgotten(db, exec, row.get("work")).await?
        {
            continue;
        }
        // Its record is what makes it known; the first answer may never have come.
        let result: Value =
            serde_json::from_str(row.get::<Option<&str>, _>("result").unwrap_or("null"))?;
        let mut v = fields(
            &result["data"],
            &["status", "pending", "uncertain", "exit_code"],
        );
        v["request_id"] = json!(row.get::<String, _>("request_id"));
        v["run_id"] = json!(row.get::<String, _>("run"));
        v["device_id"] = json!(device);
        if !v["status"].is_string() {
            v["status"] = json!("unknown");
            v["uncertain"] = json!(true);
        }
        if !v["pending"].is_boolean() {
            v["pending"] = json!(true);
        }
        // The first answer only said how it began; its record knows how it stands.
        if let Some((status, pending, code)) =
            crate::host::terminal_work::standing(db, row.get("request_id")).await?
        {
            v["uncertain"] = json!(status == "unknown");
            v["status"] = json!(status);
            v["pending"] = json!(pending);
            if code.is_some() {
                v["exit_code"] = json!(code);
            }
        }
        items.push(v);
        if items.len() > q.count()? {
            break;
        }
    }
    Ok(items)
}
async fn original_run(db: &mut SqliteConnection, who: &Principal, id: &str) -> Result<Value> {
    let mut rows = runs(db, who, &Page::default(), Some(id)).await?;
    if rows.len() != 1 {
        return Err("not_found".into());
    }
    Ok(rows.remove(0))
}
async fn terminals(State(s): State<Store>, h: HeaderMap, Query(q): Query<Page>) -> Response {
    http::reply(
        async {
            let mut db = s.readers().begin().await?;
            let who = authorize(&mut db, &h, Purpose::Chat).await?;
            let items = runs(&mut db, &who, &q, None).await?;
            Ok(page(items, q.count()?, "request_id"))
        }
        .await,
        false,
    )
}
async fn observe(
    s: &Store,
    h: &HeaderMap,
    id: &str,
    offset: i64,
    request: Option<(&str, bool)>,
) -> Result<Value> {
    let (who, mut run) = {
        let mut db = s.readers().begin().await?;
        let who = authorize(&mut db, h, Purpose::Chat).await?;
        let original = original_run(&mut db, &who, id).await?;
        (who, original)
    };
    let dev = text(&run["device_id"])?;
    let mut command =
        json!({"resource":"terminal","action":"read","run_id":id,"arguments":{"cursor":offset}});
    if let Some((op, submit)) = request {
        if op.is_empty() || op.len() > 128 {
            return Err("validation_error".into());
        }
        let key = format!("device-control:{}:{op}", who.owner);
        let dispatch = submit
            && http::action(
                s,
                h,
                Purpose::Chat,
                Command::Devices(Action::Cancel(id.to_owned(), op.to_owned())),
            )
            .await?["dispatch"]
                == true;
        if !submit {
            sqlx::query("SELECT 1 FROM agent_cancellations WHERE owner=? AND run=? AND request=? AND device=?")
                .bind(&who.owner).bind(id).bind(op).bind(dev).fetch_optional(s.readers()).await?.ok_or("not_found")?;
        }
        if dispatch {
            command["id"] = json!(key);
            command["action"] = json!("cancel");
            command["arguments"] = json!({"text":""});
        } else {
            command["action"] = json!("get");
            command["arguments"] = json!({"operation_id":key});
        }
    }
    let (response, _) = ask(s, h, dev, false, command).await?;
    let mut db = s.readers().begin().await?;
    let current = authorize(&mut db, h, Purpose::Chat).await?;
    if who.root != current.root
        || original_run(&mut db, &current, id).await?["device_id"] != dev
        || response.get("run_id").is_some_and(|v| v != id)
    {
        return Err("not_found".into());
    }
    if let Some((op, _)) = request {
        run = json!({"request_id":op,"run_id":id});
    }
    if response.get("error").is_some() || response["status"] == "not_found" {
        run["status"] = json!("unknown");
        run["pending"] = json!(true);
        run["uncertain"] = json!(true);
        if request.is_none() {
            run["output_unavailable"] = json!(true);
        }
    } else {
        for field in [
            "status",
            "pending",
            "uncertain",
            "output",
            "exit_code",
            "next_cursor",
            "output_lost",
            "completion",
        ] {
            if request.is_some() && !matches!(field, "status" | "pending" | "uncertain") {
                continue;
            }
            if let Some(value) = response.get(field) {
                run[field] = value.clone();
            }
        }
    }
    Ok(run)
}
async fn terminal(
    State(s): State<Store>,
    h: HeaderMap,
    Path(run): Path<String>,
    Query(q): Query<Page>,
) -> Response {
    http::reply(
        async { observe(&s, &h, &run, q.offset()?, None).await }.await,
        false,
    )
}
async fn cancel(
    State(s): State<Store>,
    h: HeaderMap,
    Path(run): Path<String>,
    Json(v): Json<Value>,
) -> Response {
    http::reply(
        async {
            chat(&s, &h).await?;
            if v["action"] != "cancel" || v.as_object().is_none_or(|m| m.len() != 2) {
                return Err("validation_error".into());
            }
            observe(&s, &h, &run, 0, Some((text(&v["request_id"])?, true))).await
        }
        .await,
        false,
    )
}
async fn control_receipt(
    State(s): State<Store>,
    h: HeaderMap,
    Path((run, op)): Path<(String, String)>,
) -> Response {
    http::reply(observe(&s, &h, &run, 0, Some((&op, false))).await, false)
}

use sha2::Digest;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
#[cfg(unix)]
type Channel = BufReader<tokio::net::UnixStream>;
#[cfg(not(unix))]
type Channel = BufReader<tokio::io::DuplexStream>;
fn manager_path() -> Option<std::path::PathBuf> {
    std::env::var_os("YUKI_ENV_MANAGER_SOCKET")
        .filter(|path| !path.is_empty())
        .map(std::path::PathBuf::from)
        .or_else(|| crate::settings::get().directories.sandbox_socket.clone())
}
#[cfg(unix)]
async fn socket() -> Result<Channel> {
    use std::os::unix::fs::FileTypeExt;
    let path = manager_path().ok_or("plugin_grant_unavailable")?;
    if !path.is_absolute()
        || !std::fs::symlink_metadata(&path).is_ok_and(|m| m.file_type().is_socket())
    {
        return Err("plugin_grant_unavailable".into());
    }
    Ok(BufReader::new(tokio::net::UnixStream::connect(path).await?))
}
#[cfg(not(unix))]
async fn socket() -> Result<Channel> {
    Err("plugin_grant_unavailable".into())
}

/// The Manager's store, as it was last named on this socket. A Manager that starts again makes its socket
/// anew, so the name holds for as long as the socket is the same one and answers.
static NAMED: LazyLock<Mutex<Option<Named>>> = LazyLock::new(Mutex::default);
#[derive(Clone)]
struct Named {
    place: Place,
    /// None for a Manager without a name.
    name: Option<String>,
}
type Place = (u64, u64, i64, i64);
#[cfg(unix)]
fn place() -> Option<Place> {
    use std::os::unix::fs::MetadataExt;
    let found = std::fs::symlink_metadata(manager_path()?).ok()?;
    Some((found.dev(), found.ino(), found.ctime(), found.ctime_nsec()))
}
#[cfg(not(unix))]
fn place() -> Option<Place> {
    None
}

async fn open(method: &str, args: Value, key: Option<&str>) -> Result<(Value, Channel)> {
    let asked = place();
    let answer = exchange(method, args, key).await;
    match &answer {
        Ok((header, _)) => {
            if let (Some(place), Some(name)) = (asked, header["manager"].as_str()) {
                let name = Some(name.to_owned());
                *NAMED.lock().unwrap() = Some(Named { place, name });
            }
        }
        Err(_) => forget_manager(),
    }
    answer
}
async fn exchange(method: &str, args: Value, key: Option<&str>) -> Result<(Value, Channel)> {
    let result = timeout(Duration::from_secs(7), async {
        let mut stream = socket().await?;
        let mut message = json!({"method":method,"args":args});
        if let Some(k) = key {
            message["request_id"] = json!(k);
        }
        let data = format!("{message}\n");
        if data.len() > 262144 {
            return Err("validation_error".into());
        }
        stream.get_mut().write_all(data.as_bytes()).await?;
        let mut bytes = Vec::new();
        (&mut stream)
            .take(262145)
            .read_until(b'\n', &mut bytes)
            .await?;
        if bytes.len() > 262144 || !bytes.ends_with(b"\n") {
            return Err("plugin_grant_unavailable".into());
        }
        let header: Value = serde_json::from_slice(&bytes)?;
        if !header.is_object() {
            return Err("plugin_grant_unavailable".into());
        }
        Ok::<_, Box<dyn std::error::Error + Send + Sync>>((header, stream))
    })
    .await;
    result
        .map_err(|_| "plugin_grant_unavailable")?
        .map_err(|_| "plugin_grant_unavailable".into())
}
/// Whether the environment's Manager answers its socket. True where none is configured.
pub(crate) async fn environment_reachable() -> bool {
    manager_path().is_none()
        || timeout(Duration::from_secs(7), socket())
            .await
            .is_ok_and(|opened| opened.is_ok())
}
/// One file of Yuki's own environment, as its Manager reads it. None where no Manager is configured.
pub(crate) async fn environment_file(path: &str) -> Result<Option<Vec<u8>>> {
    use crate::media::blob::MAX_BYTES;
    if manager_path().is_none() {
        return Ok(None);
    }
    let (header, mut stream) = open("files_read", json!({"path":path}), None)
        .await
        .map_err(|_| "sandbox_unavailable")?;
    if header.get("error").is_some() {
        return Err("source_file_unavailable".into());
    }
    let size = header["size"].as_u64().ok_or("sandbox_unavailable")?;
    if size > MAX_BYTES as u64 {
        return Err("workspace_media_too_large".into());
    }
    let mut bytes = vec![0; size as usize];
    timeout(Duration::from_secs(60), stream.read_exact(&mut bytes))
        .await
        .map_err(|_| "sandbox_unavailable")?
        .map_err(|_| "sandbox_unavailable")?;
    if header["sha256"] != format!("{:x}", sha2::Sha256::digest(&bytes)).as_str() {
        return Err("file_changed_during_read".into());
    }
    Ok(Some(bytes))
}
/// Write one whole file into the environment under its original request. None when the Manager took
/// no byte of it; an answer lost after that is uncertain.
pub(super) async fn environment_write(
    args: Value,
    data: &[u8],
    request: &str,
) -> Result<Option<Value>> {
    let Ok((header, mut stream)) = open("workspace_write", args, Some(request)).await else {
        return Ok(None);
    };
    if header["ready"] != true {
        // The receipt of an earlier write under this request, or a refusal.
        return Ok(Some(header));
    }
    let answer = timeout(Duration::from_secs(300), async {
        stream.get_mut().write_all(data).await?;
        let mut line = Vec::new();
        (&mut stream)
            .take(262145)
            .read_until(b'\n', &mut line)
            .await?;
        Ok::<Value, Box<dyn std::error::Error + Send + Sync>>(serde_json::from_slice(&line)?)
    })
    .await;
    Ok(Some(match answer {
        Ok(Ok(value)) if value.is_object() => value,
        _ => json!({"error":"sandbox_unavailable","uncertain":true}),
    }))
}
/// Whether this deployment names a Manager the Host can ask.
pub(crate) fn managed() -> bool {
    manager_path().is_some()
}
/// What became of a request that may have started a command.
pub(crate) enum Submitted {
    Answer(Value),
    /// The Manager took no byte of it.
    Unsent,
    Lost,
}
/// One command with its private values, on the only method that takes them.
/// `manager` is the store it is meant for, where that is known: another one does not take it.
pub(crate) async fn submit_private(
    args: &Value,
    values: &Value,
    key: &str,
    manager: Option<&str>,
) -> Submitted {
    let mut frame =
        json!({"method":"terminal_exec_private","args":args,"request_id":key,"secret_env":values});
    if let Some(manager) = manager {
        frame["manager"] = json!(manager);
    }
    let data = format!("{frame}\n");
    if data.len() > 262144 {
        return Submitted::Answer(json!({"error":"request_too_large","admitted":false}));
    }
    let limit = Duration::from_secs(7);
    let Ok(Ok(mut stream)) = timeout(limit, socket()).await else {
        forget_manager();
        return Submitted::Unsent;
    };
    let answer = timeout(limit, async {
        stream.get_mut().write_all(data.as_bytes()).await?;
        let mut line = Vec::new();
        (&mut stream)
            .take(262145)
            .read_until(b'\n', &mut line)
            .await?;
        Ok::<Value, Box<dyn std::error::Error + Send + Sync>>(serde_json::from_slice(&line)?)
    })
    .await;
    match answer {
        Ok(Ok(value)) if value.is_object() => Submitted::Answer(value),
        _ => {
            forget_manager();
            Submitted::Lost
        }
    }
}
pub(crate) async fn rpc(method: &str, args: Value, key: &str) -> Result<Value> {
    Ok(open(method, args, Some(key)).await?.0)
}
/// The durable id of the Manager's store, asked for once per Manager. None where it has none, or none answers.
pub(crate) async fn manager() -> Option<String> {
    let place = place()?;
    let named = NAMED.lock().unwrap().clone();
    if let Some(named) = named.filter(|named| named.place == place) {
        return named.name;
    }
    let answer = rpc("manager_identity", json!({}), "manager-identity")
        .await
        .ok()?;
    let name = answer["manager"].as_str().map(str::to_owned);
    *NAMED.lock().unwrap() = Some(Named {
        place,
        name: name.clone(),
    });
    name
}
/// The next command asks for the name again.
pub(crate) fn forget_manager() {
    *NAMED.lock().unwrap() = None;
}
pub(super) async fn read_manager(method: &str) -> Result<Value> {
    let v = rpc(method, json!({}), &credentials::random::<24>()?).await?;
    if v.get("error").is_some() {
        return Err("plugin_grant_unavailable".into());
    }
    Ok(v)
}
pub(super) fn public_control(v: &Value) -> Value {
    if !v.is_object() {
        return Value::Null;
    }
    fields(
        v,
        &[
            "holder",
            "lease_id",
            "device_id",
            "device_label",
            "work_id",
            "since",
        ],
    )
}
fn public_record(v: &Value) -> Value {
    if !v.is_object() {
        return Value::Null;
    }
    let mut record = fields(
        v,
        &[
            "id",
            "snapshot_id",
            "state",
            "source",
            "note",
            "size_bytes",
            "error",
        ],
    );
    if v["by"].is_object() && v["by"]["system"] != true {
        record["by"] = fields(
            &v["by"],
            &["person_id", "device_id", "device_label", "work_id"],
        );
    }
    for k in ["created_at", "started_at", "finished_at"] {
        let at = if k == "created_at" && v["point_at"].is_number() {
            &v["point_at"]
        } else {
            &v[k]
        };
        if let Some(seconds) = at.as_f64() {
            record[k] = json!(credentials::stamp(seconds as i64).ok());
        }
    }
    record
}
async fn overview(s: &Store, h: &HeaderMap) -> Result<Value> {
    admin(s, h).await?;
    let (state, screen, control, browser) = tokio::join!(
        read_manager("environment_status"),
        read_manager("display_status"),
        read_manager("control_get"),
        read_manager("tabs_list")
    );
    admin(s, h).await?;
    let state = state.unwrap_or_default();
    let control = control.unwrap_or_default();
    let browser = browser.unwrap_or_default();
    let mut tabs = vec![];
    let mut db = s.readers().acquire().await?;
    for tab in browser["tabs"].as_array().into_iter().flatten() {
        let work = tab["work_id"].as_str();
        let status = sqlx::query_scalar::<_, String>(
            "SELECT status FROM work_nodes WHERE id=? AND goal IS NOT NULL",
        )
        .bind(work)
        .fetch_optional(&mut *db)
        .await?;
        let domain = tab["url"]
            .as_str()
            .and_then(|v| reqwest::Url::parse(v).ok())
            .and_then(|v| v.host_str().map(str::to_owned))
            .unwrap_or_default();
        tabs.push(json!({"target_id":tab["target_id"],"title":tab["title"].as_str().unwrap_or_default(),"url_host":domain,
            "work_id":work.filter(|_|status.is_some()),"work_state":status,"ownership":if status.is_some(){"work"}else{"unknown"}}));
    }
    let help = control["help_requests"]
        .as_array()
        .into_iter()
        .flatten()
        .map(|r| fields(r, &["wait_id", "kind", "work_id", "note", "since"]))
        .collect::<Vec<_>>();
    let snapshots = state["snapshots"]
        .as_array()
        .map(|rows| rows.iter().map(public_record).collect::<Vec<_>>());
    Ok(
        json!({"environment":match state["ready"].as_bool(){Some(true)=>"running",Some(false)=>"stopped",None=>"unavailable"},
        "display":screen.as_ref().ok().and_then(|v|v["display"].as_str()).unwrap_or("unavailable"),
        "control":public_control(&control["control"]),"help_requests":help,"snowluma_display":snowluma_display::configured(),
        "tabs":tabs,"tabs_available":browser["available"].as_bool().unwrap_or(browser["tabs"].is_array()),
        "resources":state["limits"].as_object().map(|_|fields(&state["limits"],&["cpus","memory_mib"])),
        "snapshots":snapshots,"snapshot_keep":state["snapshot_keep"],"last_restore":public_record(&state["last_restore"]),
        "idle_sleep_minutes":state["idle_sleep_minutes"],"session":state["session"],"revision":state["generation"].as_i64().unwrap_or(0)}),
    )
}
async fn computer(State(s): State<Store>, h: HeaderMap) -> Response {
    http::reply(overview(&s, &h).await, true)
}

// Same UUIDv5 namespace and scope as the Manager's original request journal.
fn manager_key(scope: &str, request: &str) -> String {
    fn v5(namespace: &[u8], name: &str) -> [u8; 16] {
        let hash = sha1::Sha1::new()
            .chain_update(namespace)
            .chain_update(name.as_bytes())
            .finalize();
        let mut id = [0u8; 16];
        id.copy_from_slice(&hash[..16]);
        id[6] = (id[6] & 15) | 0x50;
        id[8] = (id[8] & 63) | 0x80;
        id
    }
    let ns = v5(
        &0x6ba7b8119dad11d180b400c04fd430c8u128.to_be_bytes(),
        "https://yuki.life/computer-control/v1",
    );
    let key = format!(
        "{:032x}",
        u128::from_be_bytes(v5(&ns, &format!("client:{scope}:{request}")))
    );
    format!(
        "{}-{}-{}-{}-{}",
        &key[..8],
        &key[8..12],
        &key[12..16],
        &key[16..20],
        &key[20..]
    )
}

fn normalize(kind: &str, input: &Value) -> Result<Value> {
    let mut body = json!({"action":kind});
    match kind {
        "control" => {
            let action = text(&input["action"])?;
            if !matches!(action, "take" | "return" | "transfer")
                || (action == "take") != input["lease_id"].is_null()
            {
                return Err("validation_error".into());
            }
            if action != "take" {
                credentials::uuid(text(&input["lease_id"])?)?;
            }
            body = json!({"action":action,"note":input["note"],"lease_id":input["lease_id"]});
        }
        "wake" => {}
        "sleep" => {
            body["confirm_active_work_tabs"] = json!(
                input
                    .get("confirm_active_work_tabs")
                    .unwrap_or(&Value::Bool(false))
                    .as_bool()
                    .ok_or("validation_error")?
            )
        }
        "snapshot" => body["note"] = input["note"].clone(),
        "restore" => {
            credentials::uuid(text(&input["snapshot_id"])?)?;
            body["snapshot_id"] = input["snapshot_id"].clone();
            body["confirm_active_work"] = json!(
                input
                    .get("confirm_active_work")
                    .unwrap_or(&Value::Bool(false))
                    .as_bool()
                    .ok_or("validation_error")?
            );
        }
        _ => return Err("validation_error".into()),
    }
    if !body["note"].is_null()
        && body["note"]
            .as_str()
            .is_none_or(|s| s.chars().count() > 500)
    {
        return Err("validation_error".into());
    }
    if input.as_object().is_none_or(|m| {
        m.keys().any(|k| {
            k != "request_id" && (body.get(k).is_none() || k == "action" && kind != "control")
        })
    }) {
        return Err("validation_error".into());
    }
    Ok(body)
}
async fn reserve(
    db: &mut SqliteConnection,
    who: &Principal,
    kind: &str,
    input: &Value,
) -> Result<Value> {
    let request = text(&input["request_id"])?;
    credentials::uuid(request)?;
    let body = normalize(kind, input)?;
    let class = format!("client.computer.{kind}");
    let digest = credentials::fingerprint(&class, &who.request_person, &body);
    let scope = who.request_scope();
    let key = manager_key(scope, request);
    if let Some(row) = receipts::before_mutation(db, who, request).await? {
        if row.get::<&str, _>("digest") != digest || row.get::<&str, _>("class") != class {
            return Err("request_conflict".into());
        }
        let value: Value = serde_json::from_str(row.get("result"))?;
        if value != json!({}) {
            return Ok(json!({"settled":value}));
        }
        let saved: String = sqlx::query_scalar(
            "SELECT actor FROM computer_requests WHERE owner=? AND scope=? AND operation=?",
        )
        .bind(&who.request_person)
        .bind(scope)
        .bind(request)
        .fetch_one(&mut *db)
        .await?;
        let actor: Value = serde_json::from_str(&saved)?;
        let original = credentials::device(db, text(&actor["device_id"])?, Purpose::Chat).await?;
        if !original.admin || original.root != who.root {
            return Err("forbidden".into());
        }
        return Ok(json!({"actor":actor,"digest":digest,"body":body,"key":key}));
    }
    let label: String = sqlx::query_scalar("SELECT label FROM personal_devices WHERE id=?")
        .bind(&who.device)
        .fetch_one(&mut *db)
        .await?;
    let actor = json!({"device_id":who.device,"person_id":who.root,"device_label":label});
    sqlx::query("INSERT INTO personal_receipts(owner,scope,operation,class,digest,result) VALUES(?,?,?,?,?,'{}')")
        .bind(&who.request_person).bind(scope).bind(request).bind(class).bind(&digest).execute(&mut *db).await?;
    sqlx::query("INSERT INTO computer_requests VALUES(?,?,?,?,?)")
        .bind(&who.request_person)
        .bind(scope)
        .bind(request)
        .bind(&who.device)
        .bind(actor.to_string())
        .execute(db)
        .await?;
    Ok(json!({"actor":actor,"digest":digest,"body":body,"key":key}))
}
pub(super) fn receipt(who: &Principal, row: &sqlx::sqlite::SqliteRow) -> Result<Value> {
    if !who.admin {
        return Err("forbidden".into());
    }
    let result: Value = serde_json::from_str(row.get("result"))?;
    Ok(
        json!({"found":true,"operation_kind":row.get::<String,_>("class"),"payload_hash":row.get::<String,_>("digest"),
        "status":if result==json!({}){"unknown"}else if result.get("error").is_some(){"failed"}else{"succeeded"},"result":result}),
    )
}

fn settled(v: Value) -> Result<Value> {
    if let Some(reason) = v.get("error").and_then(Value::as_str) {
        return Err(match reason {
            "idempotency_conflict" => "request_conflict",
            "snapshot_not_found" => "not_found",
            "forbidden" => "forbidden",
            "unauthenticated" => "unauthenticated",
            _ => "precondition_failed",
        }
        .into());
    }
    Ok(v)
}
async fn perform(s: &Store, h: &HeaderMap, kind: &str, input: Value) -> Result<Value> {
    admin(s, h).await?;
    let op = text(&input["request_id"])?.to_owned();
    let saved = http::action(
        s,
        h,
        Purpose::Chat,
        Command::Devices(Action::Reserve(kind.to_owned(), input)),
    )
    .await?;
    if saved.get("settled").is_some() {
        return settled(saved["settled"].clone());
    }
    let key = text(&saved["key"])?;
    let mut result = rpc("control_request_get", json!({"key":key}), key).await?;
    if result["error"] == "unknown_request" {
        let mut args = saved["body"].clone();
        if (kind == "sleep" && args["confirm_active_work_tabs"] != true)
            || (kind == "restore" && args["confirm_active_work"] != true)
        {
            let env = overview(s, h).await?;
            if env["environment"] == "unavailable"
                || env["control"].is_null()
                || env["control"]["holder"] == "agent"
                || env["tabs"].as_array().into_iter().flatten().any(|t| {
                    t["ownership"] == "work"
                        && !matches!(
                            t["work_state"].as_str(),
                            Some("completed" | "failed" | "cancelled")
                        )
                })
            {
                return Err("precondition_failed".into());
            }
            if kind == "restore"
                && read_manager("environment_status").await?["active_runs"]
                    .as_array()
                    .is_some_and(|r| !r.is_empty())
            {
                return Err("precondition_failed".into());
            }
        }
        let method = match kind {
            "wake" => "display_wake",
            "sleep" => "display_sleep",
            "snapshot" => "environment_snapshot",
            "restore" => "environment_restore",
            _ => "control_set",
        };
        if kind != "control" {
            args.as_object_mut()
                .ok_or("validation_error")?
                .remove("action");
        }
        if !matches!(kind, "wake" | "sleep") {
            args["actor"] = saved["actor"].clone();
            if kind == "restore" {
                args.as_object_mut()
                    .ok_or("validation_error")?
                    .remove("confirm_active_work");
            }
        }
        let current = admin(s, h).await?;
        let actor = credentials::device(
            &mut *s.readers().acquire().await?,
            text(&saved["actor"]["device_id"])?,
            Purpose::Chat,
        )
        .await?;
        if !actor.admin || actor.root != current.root || saved["actor"]["person_id"] != current.root
        {
            return Err("forbidden".into());
        }
        result = rpc(method, args, key).await?;
    }
    if matches!(
        result["error"].as_str(),
        Some("sandbox_unavailable" | "invalid_request" | "invalid_response")
    ) {
        return Err("plugin_grant_unavailable".into());
    }
    let mut visible = fields(
        &result,
        &[
            "status",
            "state",
            "ready",
            "display",
            "generation",
            "error",
            "changed",
            "ok",
            "accepted",
        ],
    );
    for name in ["snapshot", "restore"] {
        if let Some(v) = result.get(name) {
            visible[name] = public_record(v);
        }
    }
    if let Some(v) = result.get("control") {
        visible["control"] = public_control(v);
    }
    if visible == json!({}) {
        return Err("plugin_grant_unavailable".into());
    }
    let finish = Action::Finish(op, text(&saved["digest"])?.to_owned(), visible);
    settled(http::action(s, h, Purpose::Chat, Command::Devices(finish)).await?)
}
macro_rules! computer_action {
    ($method:ident) => {
        async fn $method(State(s): State<Store>, h: HeaderMap, Json(v): Json<Value>) -> Response {
            http::reply(perform(&s, &h, stringify!($method), v).await, true)
        }
    };
}
computer_action!(control);
computer_action!(wake);
computer_action!(sleep);
computer_action!(snapshot);
computer_action!(restore);

#[derive(Deserialize)]
struct Files {
    #[serde(default)]
    path: String,
    limit: Option<u32>,
    cursor: Option<String>,
}
async fn files(State(s): State<Store>, h: HeaderMap, Query(q): Query<Files>) -> Response {
    use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
    http::reply(
        async {
            admin(&s, &h).await?;
            let limit = q.limit.unwrap_or(50);
            if !(1..=512).contains(&limit) {
                return Err("validation_error".into());
            }
            let mut after = String::new();
            if let Some(c) = q.cursor {
                let (p, k): (String, String) = serde_json::from_slice(&URL_SAFE_NO_PAD.decode(c)?)?;
                if p != q.path {
                    return Err("validation_error".into());
                }
                after = k;
            }
            let mut v = rpc(
                "files_list",
                json!({"path":q.path,"after":after,"limit":limit}),
                &credentials::random::<24>()?,
            )
            .await?;
            if v.get("error").is_some() {
                return Err("not_found".into());
            }
            admin(&s, &h).await?;
            let mark = v.as_object_mut().ok_or("not_found")?.remove("next_after");
            v["next_cursor"] = json!(mark.and_then(|c| {
                c.as_str()
                    .filter(|s| !s.is_empty())
                    .map(|k| URL_SAFE_NO_PAD.encode(json!([q.path, k]).to_string()))
            }));
            Ok(v)
        }
        .await,
        true,
    )
}
async fn file_response(s: Store, h: HeaderMap, q: Files) -> Result<Response> {
    admin(&s, &h).await?;
    if q.path.is_empty() {
        return Err("validation_error".into());
    }
    let (header, stream) = open("files_read", json!({"path":q.path}), None).await?;
    if header.get("error").is_some() {
        return Err("not_found".into());
    }
    let length = header["size"].as_u64().ok_or("not_found")?;
    let hash = text(&header["sha256"])?;
    if hash.len() != 64 || !hash.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("not_found".into());
    }
    let filename = header["name"]
        .as_str()
        .unwrap_or("download")
        .bytes()
        .map(|b| format!("%{b:02X}"))
        .collect::<String>();
    admin(&s, &h).await?;
    let body = futures_util::stream::try_unfold(
        (stream, length, s, h),
        |(mut stream, left, s, h)| async move {
            if left == 0 {
                return Ok::<_, std::io::Error>(None);
            }
            let mut bytes = vec![0; left.min(65536) as usize];
            timeout(Duration::from_secs(30), stream.read_exact(&mut bytes))
                .await
                .map_err(std::io::Error::other)??;
            admin(&s, &h)
                .await
                .map_err(|_| std::io::Error::other("permission ended"))?;
            let left = left - bytes.len() as u64;
            Ok(Some((bytes, (stream, left, s, h))))
        },
    );
    Ok(Response::builder()
        .header("content-type", "application/octet-stream")
        .header("content-length", length)
        .header("etag", format!("\"{hash}\""))
        .header("x-yuki-sha256", hash)
        .header("cache-control", "no-store")
        .header(
            "content-disposition",
            format!("attachment; filename*=UTF-8''{filename}"),
        )
        .body(axum::body::Body::from_stream(body))?)
}
async fn content(State(s): State<Store>, h: HeaderMap, Query(q): Query<Files>) -> Response {
    match file_response(s, h, q).await {
        Ok(r) => r,
        Err(e) => http::reply(Err(e), true),
    }
}

struct Ticket {
    device: String,
    expires: i64,
    // None is the workspace Manager. Some(false) is a read-only QQ screen.
    qq: Option<bool>,
}
static TICKETS: LazyLock<Mutex<BTreeMap<String, Ticket>>> = LazyLock::new(Default::default);

async fn issue_ticket(s: &Store, h: &HeaderMap, qq: Option<bool>) -> Result<Value> {
    let who = admin(s, h).await?;
    if let Some(control) = qq {
        if !snowluma_display::configured() {
            return Err("not_found".into());
        }
        if control && snowluma_display::busy() {
            return Err("precondition_failed".into());
        }
    }
    let ticket = credentials::random::<32>()?;
    let now = credentials::now()?;
    let expires = now + 60;
    let mut map = TICKETS.lock().unwrap();
    map.retain(|_, v| v.expires > now);
    if map.len() >= 4096 {
        return Err("plugin_grant_unavailable".into());
    }
    map.insert(
        credentials::hash(&ticket),
        Ticket {
            device: who.device,
            expires,
            qq,
        },
    );
    Ok(
        json!({"ticket":ticket,"expires_at":credentials::stamp(expires)?,"ws_path":"/client/v1/computer/display"}),
    )
}
async fn ticket(State(s): State<Store>, h: HeaderMap) -> Response {
    http::reply(issue_ticket(&s, &h, None).await, true)
}
#[derive(Deserialize)]
struct SnowQuery {
    control: Option<String>,
}
async fn qq_ticket(State(s): State<Store>, h: HeaderMap, Query(q): Query<SnowQuery>) -> Response {
    let control = match q
        .control
        .as_deref()
        .unwrap_or("false")
        .to_ascii_lowercase()
        .as_str()
    {
        "1" | "true" | "t" | "yes" | "y" | "on" => true,
        "0" | "false" | "f" | "no" | "n" | "off" => false,
        _ => return http::reply(Err("validation_error".into()), true),
    };
    http::reply(issue_ticket(&s, &h, Some(control)).await, true)
}
pub(super) async fn allowed(s: &Store, device: &str) -> Result<()> {
    let who =
        credentials::device(&mut *s.readers().acquire().await?, device, Purpose::Chat).await?;
    if !who.admin {
        return Err("forbidden".into());
    }
    Ok(())
}
#[derive(Deserialize)]
struct Display {
    ticket: String,
}
async fn display(
    State(s): State<Store>,
    h: HeaderMap,
    Query(q): Query<Display>,
    ws: WebSocketUpgrade,
) -> Response {
    if !h
        .get("sec-websocket-protocol")
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.split(',').any(|name| name.trim() == "binary"))
    {
        return StatusCode::FORBIDDEN.into_response();
    }
    let Some(saved) = TICKETS
        .lock()
        .unwrap()
        .remove(&credentials::hash(&q.ticket))
    else {
        return StatusCode::FORBIDDEN.into_response();
    };
    if !credentials::now().is_ok_and(|now| now < saved.expires)
        || allowed(&s, &saved.device).await.is_err()
    {
        return StatusCode::FORBIDDEN.into_response();
    }
    if let Some(control) = saved.qq {
        return snowluma_display::upgrade(s, saved.device, control, ws);
    }
    let Ok((header, stream)) = open("display_stream", json!({}), None).await else {
        return StatusCode::SERVICE_UNAVAILABLE.into_response();
    };
    if header.get("error").is_some() {
        return StatusCode::SERVICE_UNAVAILABLE.into_response();
    }
    ws.protocols(["binary"])
        .max_message_size(1 << 20)
        .on_upgrade(move |ws| async move {
            let _ = bridge(s, saved.device, stream, ws, None).await;
        })
}

// Parse complete RFB messages even across WebSocket frame boundaries. A
// viewer can request refreshes but cannot send input without the active lease.
#[derive(Default)]
struct Rfb {
    phase: u8,
    bytes: Vec<u8>,
    keys: BTreeSet<u32>,
    pointer: Option<[u8; 4]>,
}
impl Rfb {
    fn release(&mut self) -> Vec<u8> {
        let mut data = Vec::new();
        for key in std::mem::take(&mut self.keys) {
            data.extend([4, 0, 0, 0]);
            data.extend(key.to_be_bytes());
        }
        if let Some(pos) = self.pointer.take() {
            data.extend([5, 0]);
            data.extend(pos);
        }
        data
    }
    fn feed(&mut self, data: &[u8], holder: bool) -> Result<Vec<u8>> {
        self.bytes.extend_from_slice(data);
        if self.bytes.len() > 2 << 20 {
            return Err("display input too large".into());
        }
        let mut output = if holder { vec![] } else { self.release() };
        let mut offset = 0;
        while offset < self.bytes.len() {
            let b = &self.bytes[offset..];
            let n = match self.phase {
                0 => 12,
                1 | 2 => 1,
                _ => match b[0] {
                    0 => 20,
                    2 if b.len() >= 4 => 4 + 4 * usize::from(u16::from_be_bytes([b[2], b[3]])),
                    3 | 150 => 10,
                    4 => 8,
                    5 => 6,
                    6 if b.len() >= 8 => {
                        8 + i32::from_be_bytes(b[4..8].try_into()?).unsigned_abs() as usize
                    }
                    248 if b.len() >= 9 => 9 + b[8] as usize,
                    251 if b.len() >= 8 => 8 + 16 * b[6] as usize,
                    2 | 6 | 248 | 251 => break,
                    255 => 12,
                    _ => return Err("unsupported display input".into()),
                },
            };
            if b.len() < n {
                break;
            }
            let msg = &b[..n];
            if self.phase < 3 {
                match self.phase {
                    0 if msg == b"RFB 003.008\n" => output.extend_from_slice(msg),
                    1 if msg == [1] => output.push(1),
                    2 if b[0] <= 1 => output.push(1),
                    _ => return Err("invalid display handshake".into()),
                }
                self.phase += 1;
            } else if b[0] == 2 {
                let values = msg[4..]
                    .chunks_exact(4)
                    .filter(|v| *v != (-316i32).to_be_bytes() && *v != (-309i32).to_be_bytes())
                    .collect::<Vec<_>>();
                output.extend([2, 0]);
                output.extend((values.len() as u16).to_be_bytes());
                for value in values {
                    output.extend_from_slice(value);
                }
            } else if holder || !matches!(b[0], 4 | 5 | 6 | 251 | 255) {
                if b[0] == 4 {
                    let key = u32::from_be_bytes(msg[4..8].try_into()?);
                    if b[1] != 0 {
                        self.keys.insert(key);
                    } else {
                        self.keys.remove(&key);
                    }
                }
                if b[0] == 5 {
                    self.pointer = if b[1] == 0 {
                        None
                    } else {
                        Some(msg[2..6].try_into()?)
                    };
                }
                if b[0] == 255 && b[1] != 0 {
                    return Err("unsupported display key".into());
                }
                output.extend_from_slice(msg);
            }
            offset += n;
        }
        self.bytes.drain(..offset);
        Ok(output)
    }
}
pub(super) async fn bridge(
    s: Store,
    device: String,
    stream: impl tokio::io::AsyncRead + tokio::io::AsyncWrite + Unpin,
    mut ws: WebSocket,
    qq: Option<bool>,
) -> Result<()> {
    let (mut reader, mut writer) = tokio::io::split(stream);
    let mut buffer = vec![0u8; 65536];
    let mut parser = Rfb {
        phase: if qq.is_some() { 2 } else { 0 },
        ..Rfb::default()
    };
    let mut tick = tokio::time::interval(Duration::from_millis(500));
    let mut shutdown = s.draining_http.subscribe();
    let outcome:Result<()>=async {
    loop {
        tokio::select! {
            _=shutdown.changed()=>break,
            result=reader.read(&mut buffer)=>{
                let n=result?;if n==0{break}
                allowed(&s,&device).await?;
                ws.send(Message::Binary(buffer[..n].to_vec().into())).await?;
            }
            next=ws.recv()=>{
                let Some(message)=next else{break};
                match message?{
                    Message::Binary(input)=>{
                        allowed(&s,&device).await?;
                        let holder=if let Some(control)=qq {
                            control
                        } else {
                            let control=read_manager("control_get").await?;
                            allowed(&s,&device).await?;
                            control["control"]["holder"]=="human" && control["control"]["device_id"]==device
                        };
                        writer.write_all(&parser.feed(&input,holder)?).await?;
                    }
                    Message::Close(_)=>break,
                    Message::Ping(_)|Message::Pong(_)=>{},
                    _=>break
                }
            }
            _=tick.tick()=>{
                allowed(&s,&device).await?;
                if qq.is_none() && (!parser.keys.is_empty() || parser.pointer.is_some()){
                    let v=read_manager("control_get").await?;
                    if v["control"]["holder"]!="human" || v["control"]["device_id"]!=device {
                        writer.write_all(&parser.release()).await?;
                    }
                }
            }
        }
    }
    Ok(())
    }.await;
    writer.write_all(&parser.release()).await?;
    outcome
}
