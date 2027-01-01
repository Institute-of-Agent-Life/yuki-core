use super::{
    Command,
    client21::Mutation,
    credentials::{self, Principal, Purpose},
    http, views, work,
};
use crate::{Result, operator::domain, store::Store};
use axum::{
    Json, Router,
    body::Bytes,
    extract::{DefaultBodyLimit, Path, Query, State},
    http::HeaderMap,
    response::{IntoResponse, Response},
    routing::{get, put},
};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Row, SqliteConnection};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Route {
    request_id: String,
    expected_revision: u64,
    binding_id: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Reset {
    request_id: String,
    expected_revision: u64,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Upload {
    request_id: String,
    expected_revision: u64,
    sha256: String,
    size: usize,
}
#[derive(Deserialize)]
struct Conversation {
    conversation_id: String,
}
type Variants = Vec<(u32, Vec<u8>)>;
pub enum Action {
    Route(Route),
    Avatar(Reset, Option<(String, Variants)>),
}
async fn profile(db: &mut SqliteConnection) -> Result<Value> {
    domain::get(db, "character-profile")
        .await?
        .ok_or_else(|| "character_unavailable".into())
}
pub(super) async fn route(db: &mut SqliteConnection, who: &Principal) -> Result<Value> {
    let row=sqlx::query("SELECT e.actor_stage,c.platform,r.enabled,v.revision FROM proactive_routes r JOIN proactive_versions v ON v.person=r.person JOIN entries e ON r.entry=e.id JOIN assignments a ON a.id=e.actor_stage JOIN accounts c ON c.id=a.account_id WHERE r.person=?").bind(&who.root).fetch_optional(db).await?;
    Ok(match row {
        Some(r) => {
            json!({"binding_id":r.get::<&str,_>(0),"platform":r.get::<&str,_>(1),"paused":!r.get::<bool,_>(2),"revision":r.get::<i64,_>(3)})
        }
        None => json!({"binding_id":null,"platform":null,"paused":true,"revision":0}),
    })
}
async fn change_route(db: &mut SqliteConnection, who: &Principal, b: &Route) -> Result<Value> {
    let kind = "client.proactive_route";
    let op = Mutation::new(
        who,
        &b.request_id,
        kind,
        &b.binding_id,
        json!({"expected_revision":b.expected_revision}),
    )?;
    if let Some(old) = op.previous(db).await? {
        return Ok(old);
    }
    let entry = destination(db, who, &b.binding_id, Some(b.expected_revision)).await?;
    select(db, who, &entry).await?;
    let event = work::action_event(db, who, &b.request_id, kind).await?;
    let result = route(db, who).await?;
    op.record(db, event, result).await
}
/// The private conversation a binding of this person's is reached in.
pub(super) async fn destination(
    db: &mut SqliteConnection,
    who: &Principal,
    binding: &str,
    expected: Option<u64>,
) -> Result<String> {
    let rows=sqlx::query("SELECT e.id,r.person IS NOT NULL FROM assignments a JOIN persons p ON p.id=a.original_person AND p.enabled LEFT JOIN entries e ON e.actor_stage=a.id AND e.scope='private' AND e.closed_at IS NULL AND EXISTS(SELECT 1 FROM assignments bot WHERE bot.id=e.bot_stage AND bot.kind='self' AND bot.status='active') LEFT JOIN proactive_routes r ON r.entry=e.id AND r.person=?1 WHERE a.kind='person' AND a.status='active' AND a.id=?2 AND coalesce(p.current_root,p.id)=?1 ORDER BY 2 DESC LIMIT 2").bind(&who.root).bind(binding).fetch_all(&mut *db).await?;
    let first = rows.first().ok_or("not_found")?;
    if let Some(expected) = expected
        && route(db, who).await?["revision"] != expected
    {
        return Err("version_conflict".into());
    }
    if rows.len() > 1 && !first.get::<bool, _>(1) {
        return Err("precondition_failed".into());
    }
    Ok(first
        .get::<Option<String>, _>(0)
        .ok_or("precondition_failed")?)
}
pub(super) async fn select(db: &mut SqliteConnection, who: &Principal, entry: &str) -> Result<()> {
    let nonce = crate::identity::new_id(db).await?;
    sqlx::query("INSERT INTO proactive_routes(person,entry,revision,enabled) VALUES(?,?,?,1) ON CONFLICT(person) DO UPDATE SET entry=excluded.entry,revision=excluded.revision,enabled=1").bind(&who.root).bind(entry).bind(nonce).execute(db).await?;
    Ok(())
}
pub(super) async fn apply(db: &mut SqliteConnection, who: &Principal, a: &Action) -> Result<Value> {
    let Action::Avatar(body, image) = a else {
        let Action::Route(b) = a else { unreachable!() };
        return change_route(db, who, b).await;
    };
    if !who.admin {
        return Err("forbidden".into());
    }
    let mut value = profile(db).await?;
    let target = value["id"].as_str().ok_or("invalid_character")?.to_owned();
    let kind = "client.avatar";
    let op = Mutation::new(
        who,
        &body.request_id,
        kind,
        &target,
        json!({"expected_revision":body.expected_revision,"sha256":image.as_ref().map(|i|&i.0)}),
    )?;
    if let Some(old) = op.previous(db).await? {
        return Ok(old);
    }
    if value["avatar_revision"] != body.expected_revision {
        return Err("version_conflict".into());
    }
    let revision = body
        .expected_revision
        .checked_add(1)
        .ok_or("version_conflict")?;
    let mut avatar = if let Some((digest, variants)) = image {
        let mut sizes = json!({});
        for (pixels, png) in variants {
            sqlx::query("INSERT INTO character_avatar_files VALUES(?,?,?) ON CONFLICT(digest,pixels) DO NOTHING").bind(digest).bind(i64::from(*pixels)).bind(png.as_slice()).execute(&mut *db).await?;
            if *pixels < 1024 {
                sizes[pixels.to_string()] =
                    json!(format!("/client/v1/character/avatar/{digest}/{pixels}.png"));
            }
        }
        json!({"sha256":digest,"sizes":sizes})
    } else {
        value["default_avatar"].clone()
    };
    if !avatar.is_null() {
        avatar["revision"] = json!(revision);
        avatar["updated_at"] = json!(credentials::stamp(credentials::now()?)?);
    }
    value["avatar"] = avatar;
    value["avatar_revision"] = json!(revision);
    domain::put(db, "character-profile", &value).await?;
    let event = work::action_event(db, who, &body.request_id, kind).await?;
    op.record(db, event, value).await
}
fn normalize(data: Bytes) -> Result<Variants> {
    use image::{ImageFormat, imageops::FilterType};
    if data.get(..24) != Some(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR\0\0\x04\0\0\0\x04\0") {
        return Err("unsupported_image".into());
    }
    let rgba = image::load_from_memory_with_format(&data, ImageFormat::Png)?.into_rgba8();
    let mut files = Vec::new();
    for n in [64, 128, 256, 512, 1024] {
        let mut dest = std::io::Cursor::new(Vec::new());
        if n == 1024 {
            rgba.write_to(&mut dest, ImageFormat::Png)?
        } else {
            image::imageops::resize(&rgba, n, n, FilterType::Lanczos3)
                .write_to(&mut dest, ImageFormat::Png)?
        }
        files.push((n, dest.into_inner()));
    }
    Ok(files)
}
async fn set_avatar(
    State(s): State<Store>,
    h: HeaderMap,
    Query(q): Query<Upload>,
    bytes: Bytes,
) -> Response {
    http::reply(
        async {
            {
                let mut db = s.readers().begin().await?;
                if !http::current(&mut db, &h).await?.admin {
                    return Err("forbidden".into());
                }
            }
            if q.size != bytes.len() || format!("{:x}", Sha256::digest(&bytes)) != q.sha256 {
                return Err("validation_error".into());
            }
            let variants = tokio::task::spawn_blocking(move || normalize(bytes)).await??;
            let reset = Reset {
                request_id: q.request_id,
                expected_revision: q.expected_revision,
            };
            http::action(
                &s,
                &h,
                Purpose::Chat,
                Command::Profile(Action::Avatar(reset, Some((q.sha256, variants)))),
            )
            .await
        }
        .await,
        true,
    )
}
async fn reset_avatar(State(s): State<Store>, h: HeaderMap, Json(b): Json<Reset>) -> Response {
    http::reply(
        http::action(
            &s,
            &h,
            Purpose::Chat,
            Command::Profile(Action::Avatar(b, None)),
        )
        .await,
        true,
    )
}
async fn avatar_file(
    State(s): State<Store>,
    h: HeaderMap,
    Path((digest, file)): Path<(String, String)>,
) -> Response {
    let image: Result<Vec<u8>> = async {
        let mut db = s.readers().begin().await?;
        if h.contains_key("authorization") {
            http::current(&mut db, &h).await?;
        } else if file != "128.png" || profile(&mut db).await?["avatar"]["sha256"] != digest {
            return Err("unauthenticated".into());
        }
        let pixels = file
            .strip_suffix(".png")
            .ok_or("not_found")?
            .parse::<i64>()
            .map_err(|_| "not_found")?;
        sqlx::query_scalar("SELECT png FROM character_avatar_files WHERE digest=? AND pixels=?")
            .bind(digest)
            .bind(pixels)
            .fetch_optional(&mut *db)
            .await?
            .ok_or_else(|| "not_found".into())
    }
    .await;
    match image {
        Ok(bytes) => (
            [
                ("content-type", "image/png"),
                ("cache-control", "private, max-age=31536000, immutable"),
                ("x-content-type-options", "nosniff"),
            ],
            bytes,
        )
            .into_response(),
        Err(e) => http::reply(Err(e), true),
    }
}
async fn set_route(State(s): State<Store>, h: HeaderMap, Json(b): Json<Route>) -> Response {
    http::reply(
        http::action(&s, &h, Purpose::Chat, Command::Profile(Action::Route(b))).await,
        true,
    )
}

async fn activity(db: &mut SqliteConnection, who: &Principal, id: &str) -> Result<Value> {
    credentials::uuid(id)?;
    views::entry(db, who, id).await?;
    let latest:Option<(i64,String)>=sqlx::query_as("SELECT t.id,t.kind FROM control_trace_entries t JOIN executions x ON x.id=t.execution JOIN events e ON e.id=x.source WHERE e.entry_id=? AND t.expires>unixepoch() ORDER BY t.id DESC LIMIT 1").bind(id).fetch_optional(&mut *db).await?;
    let rows:Vec<i64>=sqlx::query_scalar("SELECT t.created FROM control_trace_entries t JOIN executions x ON x.id=t.execution JOIN events e ON e.id=x.source WHERE e.entry_id=? AND x.state='running' AND NOT x.cancelled AND NOT EXISTS(SELECT 1 FROM work_held h WHERE h.work=x.work_id) AND t.kind='execution' AND t.state='running' AND t.expires>unixepoch() GROUP BY x.id HAVING t.id=max(t.id) ORDER BY t.id").bind(id).fetch_all(&mut *db).await?;
    let mut sources = Vec::new();
    for start in rows {
        sources.push(
            json!({"origin":"execution","kind":"turn","started_at":credentials::stamp(start)?}),
        )
    }
    let (revision, kind) = latest.unwrap_or_default();
    let live = !sources.is_empty();
    let step = match kind.as_str() {
        "model" | "tool" | "delivery" => kind.as_str(),
        _ => "turn",
    };
    Ok(
        json!({"conversation_id":id,"evidence":if live{"executing"}else{"insufficient"},"sources":sources,"step_kind":live.then_some(step),"revision":revision}),
    )
}
async fn status(
    db: &mut SqliteConnection,
    who: &Principal,
    state: Value,
    screen: Value,
    control: Value,
) -> Result<Value> {
    let live:Vec<String>=sqlx::query_scalar("SELECT DISTINCT e.id FROM entries e JOIN assignments a ON e.actor_stage=a.id JOIN persons p ON p.id=a.original_person AND p.enabled JOIN events v ON v.entry_id=e.id JOIN executions x ON x.source=v.id JOIN control_trace_entries t ON t.execution=x.id AND t.kind='execution' AND t.state='running' AND t.expires>unixepoch() WHERE e.scope='private' AND e.closed_at IS NULL AND coalesce(p.current_root,p.id)=? AND x.state='running' AND NOT x.cancelled AND NOT EXISTS(SELECT 1 FROM work_held h WHERE h.work=x.work_id) ORDER BY e.id").bind(&who.root).fetch_all(&mut *db).await?;
    let rows:Vec<(String,i64,i64)>=sqlx::query_as("SELECT w.status,count(*),sum(w.updated >= (unixepoch()-86400)*1000) FROM work_nodes w JOIN persons p ON p.id=w.principal AND p.enabled JOIN entries e ON e.id=w.entry AND e.closed_at IS NULL WHERE coalesce(p.current_root,p.id)=? AND w.goal IS NOT NULL AND w.parent IS NULL AND NOT EXISTS(SELECT 1 FROM work_sources s JOIN invalidated_sources i ON i.source=s.event WHERE s.work=w.id) GROUP BY w.status").bind(&who.root).fetch_all(&mut *db).await?;
    let mut works = json!({"failed_recent":0});
    for (state, n, recent) in rows {
        let key = match state.as_str() {
            "active" => "running",
            "need_input" => "waiting_user",
            "failed" => {
                works["failed_recent"] = json!(recent);
                "failed"
            }
            s => s,
        };
        works[key] = json!(n);
    }
    let mine = json!({"live_conversations":live,"works":works});
    let env = json!({"state":match state["ready"].as_bool(){Some(true)=>"running",Some(false)=>"stopped",None=>"unavailable"},
 "display":screen["display"].as_str().unwrap_or("unavailable"),"generation":state["generation"],
 "control":who.admin.then(||super::devices_api::public_control(&control["control"])),
 "help_requested":(who.admin && control.is_object()).then(||control["help_requests"].as_array().is_some_and(|rows|rows.iter().any(|r|r["kind"]=="help")))});
    let p = profile(db).await?;
    let digest = Sha256::digest(serde_json::to_vec(
        &json!({"mine":mine,"environment":env,"character":[p["id"],p["revision"],p["avatar_revision"]]}),
    )?);
    let revision = digest[..6]
        .iter()
        .fold(0u64, |v, b| (v << 8) | u64::from(*b));
    Ok(
        json!({"observed_at":credentials::stamp(credentials::now()?)?,"environment":env,"mine":mine,"revision":revision}),
    )
}
async fn capabilities(db: &mut SqliteConnection, state: Value) -> Result<Value> {
    let rows:Vec<(String,String)>=sqlx::query_as("SELECT plugin,namespace FROM host_installations h WHERE h.enabled AND h.online AND EXISTS(SELECT 1 FROM core_meta WHERE key='plugin-install:'||h.plugin) AND EXISTS(SELECT 1 FROM core_meta WHERE key='plugin-approval:'||h.plugin AND json_type(value,'$.approved')='array') ORDER BY plugin").fetch_all(db).await?;
    let plugins: Vec<_> = rows
        .into_iter()
        .map(|(id, name)| json!({"id":id,"name":name,"description":""}))
        .collect();
    let tools: Vec<_> = state["tools"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|t| t["name"].is_string() && t["version"].is_string())
        .map(|t| json!({"name":t["name"],"version":t["version"]}))
        .collect();
    Ok(json!({"plugins":plugins,"environment":{"tools":tools,"desktop":state["desktop"]==true}}))
}
enum Read {
    Status,
    Capabilities,
    Route,
    Activity(String),
}
async fn read(s: Store, h: HeaderMap, op: Read) -> Response {
    http::reply(
        async {
            use super::devices_api::read_manager;
            let mut state = Value::Null;
            let mut screen = Value::Null;
            let mut control = Value::Null;
            if matches!(op, Read::Status | Read::Capabilities) {
                {
                    let mut db = s.readers().begin().await?;
                    http::current(&mut db, &h).await?;
                }
                if matches!(op, Read::Status) {
                    let (a, b, c) = tokio::join!(
                        read_manager("environment_status"),
                        read_manager("display_status"),
                        read_manager("control_get")
                    );
                    (state, screen, control) = (
                        a.unwrap_or_default(),
                        b.unwrap_or_default(),
                        c.unwrap_or_default(),
                    );
                } else {
                    state = read_manager("environment_status").await.unwrap_or_default();
                }
            }
            let mut db = s.readers().begin().await?;
            let who = http::current(&mut db, &h).await?;
            match op {
                Read::Status => status(&mut db, &who, state, screen, control).await,
                Read::Capabilities => capabilities(&mut db, state).await,
                Read::Route => route(&mut db, &who).await,
                Read::Activity(id) => activity(&mut db, &who, &id).await,
            }
        }
        .await,
        true,
    )
}
pub(super) fn router() -> Router<Store> {
    Router::new()
        .route(
            "/client/v1/activity",
            get(|State(s), h, Query(q): Query<Conversation>| {
                read(s, h, Read::Activity(q.conversation_id))
            }),
        )
        .route(
            "/client/v1/character/status",
            get(|State(s), h| read(s, h, Read::Status)),
        )
        .route(
            "/client/v1/character/capabilities",
            get(|State(s), h| read(s, h, Read::Capabilities)),
        )
        .route(
            "/client/v1/me/proactive-route",
            get(|State(s), h| read(s, h, Read::Route)).put(set_route),
        )
        .route(
            "/client/v1/character/avatar",
            put(set_avatar)
                .delete(reset_avatar)
                .layer(DefaultBodyLimit::max(16 * 1024 * 1024)),
        )
        .route(
            "/client/v1/character/avatar/{sha256}/{file}",
            get(avatar_file),
        )
}
