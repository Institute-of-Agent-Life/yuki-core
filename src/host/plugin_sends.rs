//! What a plugin sends while it answers a call (upstream `plugin_host/facades.py`, `messages` and the sends of
//! `onebot`). It is a send of the turn the call belongs to, for the person that turn acts for: the plugin names
//! neither. A send is planned and settled as any other is, so nothing leaves twice. The key the plugin gives with a
//! request names its send: the same request again reads what became of it, whatever has happened to the conversation,
//! the person or the picture since.
use super::{Change as Host, domain, grants, personal, write};
use crate::{
    Result,
    gateway::qq,
    ingress::group_recovery::Group,
    media::{blob::Snapshot, handles},
    privacy::source,
    runtime::{acting, effects},
    social::content::{self, File, Message, Native},
    store::Store,
    tools::contract::Refusal,
    work::tree,
};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Row, SqliteConnection};

const MISMATCH: &str = "plugin_send_source_mismatch";
const DENIED: &str = "permission_denied";
const INVALID: &str = "validation_error";

pub enum Change {
    /// Sends an earlier process left between their request and their end.
    Recover,
    /// A plugin asks: its id, its generation, the method, what it sent.
    Asked(String, String, String, Value),
    /// The send may not leave, and why: its execution, its operation.
    Refused(String, String, String),
}

/// Why nothing is sent. The plugin reads the code.
#[derive(Debug)]
struct Refused(&'static str);
impl std::fmt::Display for Refused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}
impl std::error::Error for Refused {}

pub(super) async fn apply(db: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::Recover => {
            for (state, now, why) in [
                ("intent", "failed", "process_interrupted"),
                ("dispatched", "unknown", crate::social::send::STOPPED),
            ] {
                sqlx::query(
                    "UPDATE operations SET state=?,result=? WHERE state=? AND action='external' AND target='send'
                     AND EXISTS(SELECT 1 FROM plugin_sends s WHERE s.execution=namespace AND s.operation=operation_id)",
                )
                .bind(now)
                .bind(json!({"error":why}).to_string())
                .bind(state)
                .execute(&mut *db)
                .await?;
            }
            Ok(Value::Null)
        }
        Change::Asked(plugin, generation, method, params) => {
            asked(db, (plugin, generation), method, params).await
        }
        Change::Refused(exec, operation, why) => {
            // Nothing of it has left. One that has begun ends by its own parts.
            sqlx::query(
                "UPDATE operations SET state='failed',result=? WHERE namespace=? AND operation_id=? AND (state='intent'
                 OR state='dispatched' AND EXISTS(SELECT 1 FROM social_parts p WHERE p.namespace=operations.namespace AND p.operation_id=operations.operation_id)
                  AND NOT EXISTS(SELECT 1 FROM social_parts p WHERE p.namespace=operations.namespace AND p.operation_id=operations.operation_id AND p.state<>'prepared'))",
            )
            .bind(json!({"error":why}).to_string())
            .bind(exec)
            .bind(operation)
            .execute(db)
            .await?;
            Ok(Value::Null)
        }
    }
}

/// The turn a plugin's call belongs to.
struct Call {
    execution: String,
    actor: String,
    operation: String,
    /// The call is still being answered by the process that asks.
    open: bool,
}

async fn asked(
    db: &mut SqliteConnection,
    (plugin, generation): (&str, &str),
    method: &str,
    params: &Value,
) -> Result<Value> {
    let grant = grants::schema(method, "plugin_to_host", params)?["grant"]
        .as_str()
        .ok_or("unknown grant")?
        .to_owned();
    domain::active(db, plugin, generation, &grant).await?;
    let handle = params["handle"].as_str().ok_or("missing call handle")?;
    let row = sqlx::query(
        "SELECT c.execution,coalesce(x.original_actor,x.origin) AS actor,c.operation,c.state='dispatched' AND c.generation=? AS open
         FROM host_calls c JOIN executions x ON x.id=c.execution
         WHERE c.handle=? AND c.plugin=? AND c.method IN('command.invoke','tool.call')",
    )
    .bind(generation)
    .bind(handle)
    .bind(plugin)
    .fetch_optional(&mut *db)
    .await?
    .ok_or("forbidden")?;
    let call = Call {
        execution: row.try_get("execution")?,
        actor: row.try_get("actor")?,
        operation: row.try_get("operation")?,
        open: row.try_get("open")?,
    };
    let operation = format!("plugin-send:{}", hash(&json!([handle, params["key"]])));
    let mut content = params.clone();
    if let Some(fields) = content.as_object_mut() {
        fields.remove("handle");
        fields.remove("key");
    }
    let digest = hash(&json!([method, content]));
    let kept: Option<String> = sqlx::query_scalar(
        "SELECT s.digest FROM plugin_sends s
         WHERE s.execution=? AND s.operation=?",
    )
    .bind(&call.execution)
    .bind(&operation)
    .fetch_optional(&mut *db)
    .await?;
    let named = json!({"execution":call.execution,"actor":call.actor,"operation":operation});
    if let Some(first) = kept {
        let mut named = named;
        if first != digest {
            named["refused"] = json!("idempotency_conflict");
        }
        // Only the writer that inserted this key may start delivery.
        named["go"] = json!(false);
        return Ok(named);
    }
    if !call.open {
        return Err("forbidden".into());
    }
    sqlx::query("SAVEPOINT plugin_send")
        .execute(&mut *db)
        .await?;
    let made = accept(db, plugin, &call, (&operation, &digest), method, params).await;
    if made.is_err() {
        sqlx::query("ROLLBACK TO plugin_send")
            .execute(&mut *db)
            .await?;
    }
    sqlx::query("RELEASE plugin_send").execute(&mut *db).await?;
    match made {
        Ok(()) => {
            let mut named = named;
            named["go"] = json!(true);
            Ok(named)
        }
        Err(error) => match error.downcast_ref::<Refused>() {
            Some(refused) => Ok(json!({"refused":refused.0})),
            None => Err(error),
        },
    }
}

fn hash(value: &Value) -> String {
    format!("{:x}", Sha256::digest(value.to_string()))
}

/// The conversation of the turn, and whom the turn acts for.
struct Scene {
    group: bool,
    space: Option<String>,
    raw: Option<String>,
    human: Option<String>,
    platform: String,
    namespace: String,
    person: Option<acting::Person>,
}

async fn scene(db: &mut SqliteConnection, call: &Call) -> Result<Scene> {
    let entry = tree::scope(db, &call.execution, &call.actor, true)
        .await
        .map_err(|_| Refused(MISMATCH))?
        .entry;
    // A conversation begun anew since is not the one the plugin was called in.
    let current: bool = sqlx::query_scalar(
        "SELECT NOT EXISTS(SELECT 1 FROM main_turns t LEFT JOIN main_windows w ON w.conversation=t.conversation
          WHERE t.execution=? AND t.window<>coalesce(w.generation,1))",
    )
    .bind(&call.execution)
    .fetch_one(&mut *db)
    .await?;
    if !current {
        return Err(Refused(MISMATCH).into());
    }
    let row = sqlx::query(
        "SELECT d.scope,d.space,d.actor_stage,s.id AS subject,a.platform,a.namespace FROM entries d
         JOIN assignments b ON b.id=d.bot_stage JOIN accounts a ON a.id=b.account_id
         LEFT JOIN contact_spaces s ON d.scope='group' AND (s.space_key=d.space OR s.id=lower(d.space)) WHERE d.id=? LIMIT 1",
    )
    .bind(entry)
    .fetch_optional(&mut *db)
    .await?
    .ok_or(Refused(MISMATCH))?;
    Ok(Scene {
        group: row.try_get::<&str, _>("scope")? == "group",
        space: row.try_get("subject")?,
        raw: row.try_get("space")?,
        human: row.try_get("actor_stage")?,
        platform: row.try_get("platform")?,
        namespace: row.try_get("namespace")?,
        person: acting::person(db, &call.execution).await?,
    })
}

impl Scene {
    fn admin(&self) -> bool {
        self.person.as_ref().is_some_and(|person| person.admin)
    }

    /// Where a message to a group goes: nowhere else than here for this turn, or to the named one (upstream
    /// `_require_group_scope`).
    fn space(&self, named: Option<&str>) -> Result<Option<Value>> {
        let own = self.space.as_deref().filter(|_| self.group);
        match named {
            None if self.group => Ok(None),
            None => Err(Refused("invalid_target").into()),
            Some(id) if own.is_some_and(|own| own.eq_ignore_ascii_case(id)) => Ok(None),
            Some(id) if self.admin() => Ok(Some(json!({"space_id":id}))),
            Some(_) => Err(Refused(DENIED).into()),
        }
    }

    /// Whether the turn may write to this person: whom it acts for, whom its message mentions, or anybody for an
    /// administrator (upstream `_require_user_scope`). True when it is whom it acts for.
    async fn reaches(
        &self,
        db: &mut SqliteConnection,
        execution: &str,
        person: &str,
    ) -> Result<bool> {
        let root: Option<String> =
            sqlx::query_scalar("SELECT coalesce(current_root,id) FROM persons WHERE id=lower(?)")
                .bind(person)
                .fetch_optional(&mut *db)
                .await?;
        let Some(root) = root else {
            return Err(Refused(DENIED).into());
        };
        if self.person.as_ref().is_some_and(|own| own.root == root) {
            return Ok(true);
        }
        let mentioned: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM executions x JOIN events e ON e.id=x.source JOIN json_each(e.mentions) m
              JOIN persons p ON p.id=json_extract(m.value,'$.original') WHERE x.id=? AND coalesce(p.current_root,p.id)=?)",
        )
        .bind(execution)
        .bind(&root)
        .fetch_one(db)
        .await?;
        if mentioned || self.admin() {
            Ok(false)
        } else {
            Err(Refused(DENIED).into())
        }
    }

    async fn person(
        &self,
        db: &mut SqliteConnection,
        execution: &str,
        named: Option<&str>,
    ) -> Result<Option<Value>> {
        let own = self.person.as_ref().map(|person| person.root.clone());
        let id = named.map(str::to_owned).or(own).ok_or(Refused(DENIED))?;
        let own = self.reaches(db, execution, &id).await?;
        Ok((self.group || !own).then(|| json!({"person_id":id})))
    }

    /// A QQ group by its number.
    async fn qq_group(&self, db: &mut SqliteConnection, native: &str) -> Result<Option<Value>> {
        let own = match self.raw.as_deref().filter(|_| self.group) {
            Some(raw) => Group::parse(raw, &self.platform, &self.namespace)?,
            None => None,
        };
        if own.is_some_and(|own| own.namespace == self.namespace && own.native == native) {
            return Ok(None);
        }
        let id: Option<String> =
            sqlx::query_scalar("SELECT id FROM contact_spaces WHERE space_key=?")
                .bind(json!(["qq", self.namespace, native]).to_string())
                .fetch_optional(db)
                .await?;
        self.space(Some(&id.ok_or(Refused(DENIED))?))
    }

    /// A QQ account by its number.
    async fn qq_user(
        &self,
        db: &mut SqliteConnection,
        execution: &str,
        native: &str,
    ) -> Result<Option<Value>> {
        let held: Option<(String, String)> = sqlx::query_as(
            "SELECT s.id,s.original_person FROM accounts a JOIN assignments s ON s.account_id=a.id AND s.kind='person' AND s.status='active'
             WHERE a.platform='qq' AND a.namespace=? AND a.native=? AND s.original_person IS NOT NULL",
        )
        .bind(&self.namespace)
        .bind(native)
        .fetch_optional(&mut *db)
        .await?;
        let (stage, person) = held.ok_or(Refused(DENIED))?;
        self.reaches(db, execution, &person).await?;
        let here = !self.group && self.human.as_deref() == Some(&stage);
        Ok((!here).then(|| json!({"binding_id":stage})))
    }
}

/// Multiple sends may share the same call. Allocate their positions inside the writer transaction.
async fn next_ordinal(db: &mut SqliteConnection, call: &Call) -> Result<i64> {
    Ok(sqlx::query_scalar(
        "SELECT coalesce(max(ordinal)+1,0) FROM operations WHERE namespace=? AND parent=?",
    )
    .bind(&call.execution)
    .bind(&call.operation)
    .fetch_one(db)
    .await?)
}

async fn accept(
    db: &mut SqliteConnection,
    plugin: &str,
    call: &Call,
    (operation, digest): (&str, &str),
    method: &str,
    params: &Value,
) -> Result<()> {
    let scene = scene(db, call).await?;
    let exec = call.execution.as_str();
    let text = |name: &str| params[name].as_str();
    let native = method.starts_with("onebot.");
    if native && scene.platform != "qq" {
        return Err(Refused(DENIED).into());
    }
    let mut media = None;
    let message = match method {
        "message.send_group" => Message {
            target: scene.space(text("space_id"))?,
            text: spoken(text("text"))?,
            ..Message::default()
        },
        "message.send_private" => Message {
            target: scene.person(db, exec, text("person_id")).await?,
            text: spoken(text("text"))?,
            ..Message::default()
        },
        "message.send_image" => {
            let target = if text("target_type") == Some("group") {
                scene.space(text("target_id"))?
            } else {
                scene.person(db, exec, text("target_id")).await?
            };
            let version = picture(db, plugin, call, operation, text("artifact_id")).await?;
            media = Some(version.clone());
            Message {
                target,
                file: Some(File {
                    artifact_id: Some(version),
                    ..File::default()
                }),
                ..Message::default()
            }
        }
        "onebot.send_group" | "onebot.send_private" => {
            let said = vec![json!({"type":"text","data":{"text":spoken(text("text"))?}})];
            let target = if method == "onebot.send_group" {
                let group = text("group_id").ok_or(Refused(INVALID))?;
                scene.qq_group(db, group).await?
            } else {
                let user = text("user_id").ok_or(Refused(INVALID))?;
                scene.qq_user(db, exec, user).await?
            };
            raw(target, said, Map::new())
        }
        "onebot.send_music" => {
            // To the conversation of the turn: a card names no other.
            let target = if scene.group {
                None
            } else {
                scene.person(db, exec, None).await?
            };
            raw(target, vec![card(&params["card"])?], Map::new())
        }
        "onebot.mutate" => {
            if !scene.admin() {
                return Err(Refused(DENIED).into());
            }
            let (group, id, segments, extra) = action(params)?;
            let target = if group {
                scene.qq_group(db, &id).await?
            } else {
                scene.qq_user(db, exec, &id).await?
            };
            raw(target, segments, extra)
        }
        _ => return Err("unknown plugin send".into()),
    };
    message.validate().map_err(|_| Refused(INVALID))?;
    let ordinal = next_ordinal(db, call).await?;
    effects::apply(
        db,
        &effects::Action::Intent {
            execution: exec.into(),
            id: operation.into(),
            actor: call.actor.clone(),
            action: effects::Operation::External,
            target: "send".into(),
            payload: serde_json::to_string(&message)?,
            parent: Some(call.operation.clone()),
            ordinal: Some(ordinal),
        },
    )
    .await?;
    if native {
        // To the QQ conversation of the turn, wherever its Work sends to by now.
        sqlx::query("DELETE FROM personal_send_moves WHERE execution=? AND operation=?")
            .bind(exec)
            .bind(operation)
            .execute(&mut *db)
            .await?;
    }
    sqlx::query("INSERT INTO plugin_sends(execution,operation,digest,media) VALUES(?,?,?,?)")
        .bind(exec)
        .bind(operation)
        .bind(digest)
        .bind(media)
        .execute(db)
        .await?;
    Ok(())
}

fn spoken(text: Option<&str>) -> Result<String> {
    let text = content::outbound_text(text.unwrap_or_default());
    if text.is_empty() {
        return Err(Refused(INVALID).into());
    }
    Ok(text)
}

fn raw(target: Option<Value>, message: Vec<Value>, params: Map<String, Value>) -> Message {
    Message {
        target,
        onebot: Some(Native { message, params }),
        ..Message::default()
    }
}

/// A picture this plugin published, as it is now, for this one send.
async fn picture(
    db: &mut SqliteConnection,
    plugin: &str,
    call: &Call,
    operation: &str,
    id: Option<&str>,
) -> Result<String> {
    const GONE: Refused = Refused("media_unavailable");
    let row = sqlx::query(
        "SELECT v.execution,v.source,v.filename,v.mime,v.kind,v.digest,b.bytes,x.source AS event FROM host_media_uploads u
         JOIN host_calls c ON c.handle=u.handle AND c.plugin=? JOIN media_versions v ON v.id=u.version AND v.digest=u.digest
         JOIN media_objects b ON b.digest=v.digest JOIN executions x ON x.id=v.execution
         WHERE v.id=? AND u.notification_expires>CAST(unixepoch('subsec')*1000 AS INTEGER) LIMIT 1",
    )
    .bind(plugin)
    .bind(id)
    .fetch_optional(&mut *db)
    .await?
    .ok_or(GONE)?;
    let producer: String = row.try_get("execution")?;
    let source: Option<i64> = row.try_get("event")?;
    if source::product_erased(db, &producer, source).await? {
        return Err(GONE.into());
    }
    // It goes when what it was made of does.
    for event in [source, row.try_get("source")?].into_iter().flatten() {
        depend(db, &call.execution, event).await?;
    }
    sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?,event FROM main_dependencies WHERE execution=?")
        .bind(&call.execution)
        .bind(&producer)
        .execute(&mut *db)
        .await?;
    let kept = handles::version(
        db,
        &handles::Version {
            exec: &call.execution,
            actor: &call.actor,
            op: &format!("{operation}:media"),
            requested: None,
            basis: row.try_get("digest")?,
            filename: row.try_get("filename")?,
            kind: row.try_get("kind")?,
            mime: row.try_get("mime")?,
            source: None,
        },
        &Snapshot::new(row.try_get("bytes")?)?,
    )
    .await?;
    Ok(kept["artifact_id"].as_str().ok_or(GONE)?.to_owned())
}

async fn depend(db: &mut SqliteConnection, execution: &str, event: i64) -> Result<()> {
    sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
        .bind(execution)
        .bind(event)
        .execute(db)
        .await?;
    Ok(())
}

/// A music card: one the platform has, or one of the plugin's own.
fn card(card: &Value) -> Result<Value> {
    let data = if let Some(provider) = card["provider"].as_str() {
        let provider = match provider.trim().to_lowercase().as_str() {
            "163" | "netease" => "163",
            "qq" => "qq",
            "kugou" => "kugou",
            "kuwo" => "kuwo",
            "migu" => "migu",
            _ => return Err(Refused(INVALID).into()),
        };
        let id = card["resource_id"].as_str().unwrap_or_default().trim();
        if !(1..=128).contains(&id.len())
            || !id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_.:-".contains(&b))
        {
            return Err(Refused(INVALID).into());
        }
        json!({"type":provider,"id":id})
    } else {
        let line = |name: &str, least: usize, most: usize| -> Result<String> {
            let text = card[name].as_str().unwrap_or_default();
            let text = text.split_whitespace().collect::<Vec<_>>().join(" ");
            if !(least..=most).contains(&text.chars().count()) {
                return Err(Refused(INVALID).into());
            }
            Ok(text)
        };
        json!({"type":"custom","url":public(&card["url"])?,"image":public(&card["image"])?,
            "title":line("title",1,200)?,"singer":line("singer",0,200)?,"content":line("content",0,500)?})
    };
    Ok(json!({"type":"music","data":data}))
}

/// An address anybody can open (upstream `web/base.py` `normalize_public_url`).
fn public(address: &Value) -> Result<String> {
    use std::net::{Ipv4Addr, Ipv6Addr};
    fn open4(ip: Ipv4Addr) -> bool {
        let [a, b, c, _] = ip.octets();
        !(ip.is_private()
            || ip.is_loopback()
            || ip.is_link_local()
            || ip.is_multicast()
            || ip.is_documentation()
            || a == 0
            || a >= 240
            || (a, b, c) == (192, 0, 0)
            || a == 198 && matches!(b, 18 | 19))
    }
    fn open6(ip: Ipv6Addr) -> bool {
        match ip.to_ipv4_mapped() {
            Some(ip) => open4(ip),
            None => {
                ip.segments()[0] & 0xe000 == 0x2000
                    && (ip.segments()[0], ip.segments()[1]) != (0x2001, 0xdb8)
            }
        }
    }
    let refused = || Refused(INVALID);
    let mut url =
        reqwest::Url::parse(address.as_str().unwrap_or_default().trim()).map_err(|_| refused())?;
    let host = url
        .host_str()
        .unwrap_or_default()
        .trim_end_matches('.')
        .to_lowercase();
    let bare = host.trim_start_matches('[').trim_end_matches(']');
    let open = if let Ok(ip) = bare.parse::<Ipv4Addr>() {
        open4(ip)
    } else if let Ok(ip) = bare.parse::<Ipv6Addr>() {
        open6(ip)
    } else {
        host.contains('.')
            && ![
                ".localhost",
                ".local",
                ".internal",
                ".lan",
                ".home",
                ".docker",
            ]
            .iter()
            .any(|end| host.ends_with(end))
    };
    if !matches!(url.scheme(), "http" | "https")
        || !url.username().is_empty()
        || url.password().is_some()
        || !open
    {
        return Err(refused().into());
    }
    url.set_fragment(None);
    Ok(url.into())
}

/// What an administrator's plugin may do with a raw action: say something (upstream `call_mutating_action`). Whether
/// it is a group, its number or the account's, the segments, and what else the action carries.
type Raw = (bool, String, Vec<Value>, Map<String, Value>);
fn action(params: &Value) -> Result<Raw> {
    let invalid = || Refused(INVALID);
    let mut given = params["params"].as_object().ok_or(invalid())?.clone();
    let id = |value: Option<Value>| match value {
        Some(Value::String(id)) if !id.is_empty() => Some(id),
        Some(Value::Number(id)) if id.as_i64() != Some(0) => Some(id.to_string()),
        _ => None,
    };
    let (group, user) = (id(given.remove("group_id")), id(given.remove("user_id")));
    let kind = given.remove("message_type");
    let kind = kind.as_ref().and_then(Value::as_str).unwrap_or_default();
    let (group, id) = match (
        params["action"].as_str().unwrap_or_default().trim(),
        group,
        user,
    ) {
        ("send_group_msg", Some(id), None) => (true, id),
        ("send_private_msg", None, Some(id)) => (false, id),
        ("send_msg", Some(id), None) if matches!(kind, "" | "group") => (true, id),
        ("send_msg", None, Some(id)) if matches!(kind, "" | "private") => (false, id),
        ("send_group_msg" | "send_private_msg" | "send_msg", _, _) => return Err(invalid().into()),
        _ => return Err(Refused("not_supported").into()),
    };
    let said = match given.remove("message") {
        Some(Value::String(text)) => vec![json!({"type":"text","data":{"text":text}})],
        Some(Value::Array(segments)) => segments,
        _ => return Err(invalid().into()),
    };
    let mut segments = Vec::with_capacity(said.len());
    for mut segment in said {
        if !segment["data"].is_object() {
            return Err(invalid().into());
        }
        if segment["type"] == "text" {
            let text = segment["data"]["text"].as_str().ok_or(invalid())?;
            let text = content::outbound_text(text);
            if text.is_empty() {
                continue;
            }
            segment["data"]["text"] = json!(text);
        }
        segments.push(segment);
    }
    // A quote alone says nothing.
    if segments.iter().all(|segment| segment["type"] == "reply") {
        return Err(invalid().into());
    }
    Ok((group, id, segments, given))
}

async fn record(store: &Store, change: Change) -> Result<Value> {
    write(store, Host::PluginSend(Box::new(change))).await
}

/// Before any plugin runs: nothing an earlier process left is sent, or sent again.
pub(super) async fn recover(store: &Store) -> Result<()> {
    record(store, Change::Recover).await.map(|_| ())
}

pub(super) async fn callback(
    store: &Store,
    plugin: &str,
    generation: &str,
    method: &str,
    params: Value,
) -> Result<Value> {
    let change = Change::Asked(plugin.into(), generation.into(), method.into(), params);
    let taken = record(store, change).await?;
    let (Some(exec), Some(actor), Some(operation)) = (
        taken["execution"].as_str(),
        taken["actor"].as_str(),
        taken["operation"].as_str(),
    ) else {
        return Ok(json!({"refused":taken["refused"]}));
    };
    if taken["go"] == true {
        let (store, exec, actor, operation) = (
            store.clone(),
            exec.to_owned(),
            actor.to_owned(),
            operation.to_owned(),
        );
        // The send ends as it began even when the plugin that asked does not wait for it.
        tokio::spawn(async move {
            if let Err(error) = deliver(&store, &exec, &actor, &operation).await {
                let why = reason(&error);
                record(&store, Change::Refused(exec, operation, why)).await?;
            }
            Result::<()>::Ok(())
        })
        .await??;
    }
    let mut told = view(&mut *store.readers().acquire().await?, exec, operation).await?;
    told["refused"] = taken["refused"].clone();
    Ok(told)
}

fn reason(error: &crate::Error) -> String {
    if let Some(refusal) = error.downcast_ref::<Refusal>() {
        refusal.error.clone()
    } else if let Some(refused) = error.downcast_ref::<crate::social::destination::Refused>() {
        refused.0.into()
    } else if error.is::<crate::social::Offline>() || error.is::<qq::NotEnqueued>() {
        "gateway_unavailable".into()
    } else {
        MISMATCH.into()
    }
}

/// The way of a send of the model (`runtime/main/transport.rs`).
async fn deliver(store: &Store, exec: &str, actor: &str, operation: &str) -> Result<()> {
    let hub = store.host.as_ref().ok_or(crate::social::Offline)?;
    let place = personal::delivery::settled(store, exec, actor, operation).await?;
    if place.is_some_and(|place| matches!(place.platform.as_str(), "app" | "acp")) {
        let publish = personal::Request::PublishWork(exec.into(), actor.into(), operation.into());
        personal::write(store, publish).await?;
        return Ok(());
    }
    if hub.deliver(store, exec, actor, operation).await?.is_some() {
        return Ok(());
    }
    let payload: String =
        sqlx::query_scalar("SELECT payload FROM operations WHERE namespace=? AND operation_id=?")
            .bind(exec)
            .bind(operation)
            .fetch_one(store.readers())
            .await?;
    crate::media::prepare_host_delivery(store, exec, actor, operation, &payload).await?;
    crate::social::deliver(store, &hub.qq, exec, operation, actor).await?;
    Ok(())
}

/// What became of a send, whoever may still write there (upstream `_send_social`, over `delivery_facts`).
async fn view(db: &mut SqliteConnection, exec: &str, operation: &str) -> Result<Value> {
    let (state, error): (String, Option<String>) = sqlx::query_as(
        "SELECT state,CASE WHEN json_valid(result) THEN json_extract(result,'$.error') END FROM operations WHERE namespace=? AND operation_id=?",
    )
    .bind(exec)
    .bind(operation)
    .fetch_one(&mut *db)
    .await?;
    let rows: Vec<(String, Option<String>, Option<i64>)> = sqlx::query_as(
        "SELECT p.state,s.locator,d.event FROM operations p
         LEFT JOIN social_parts s ON s.namespace=p.namespace AND s.child=p.operation_id
         LEFT JOIN personal_live_deliveries d ON d.namespace=p.namespace AND d.child=p.operation_id
         WHERE p.namespace=? AND p.parent=? AND (s.child IS NOT NULL OR p.target='gateway.dispatch_part') ORDER BY p.ordinal",
    )
    .bind(exec)
    .bind(operation)
    .fetch_all(db)
    .await?;
    let status = personal::moves::status;
    // A refusal before handoff leaves the planned parts prepared, but the send is final.
    let whole =
        if rows.is_empty() || (state == "failed" && rows.iter().all(|part| part.0 == "intent")) {
            status(&state)
        } else if rows.iter().all(|part| part.0 == "confirmed") {
            "succeeded"
        } else if rows
            .iter()
            .any(|part| !matches!(part.0.as_str(), "confirmed" | "failed"))
        {
            // Part of it may be there, or may still have been meant to go.
            "uncertain"
        } else {
            "failed"
        };
    let unknown = !matches!(whole, "succeeded" | "failed");
    let parts: Vec<Value> = rows
        .iter()
        .map(|(state, locator, event)| json!({"status":status(state),"message_id":locator,"event_id":event}))
        .collect();
    Ok(
        json!({"operation_id":operation,"status":if unknown {"unknown"} else {whole},
        "uncertain":unknown,"retryable":false,"error":error,"parts":parts}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn repeated_keys_do_not_restart_pending_sends() -> Result<()> {
        use sqlx::Connection;
        let mut db = SqliteConnection::connect("sqlite::memory:").await?;
        sqlx::raw_sql(
            r#"CREATE TABLE executions(id TEXT PRIMARY KEY,original_actor TEXT,origin TEXT);
               INSERT INTO executions VALUES('turn','actor',NULL);
               CREATE TABLE persons(id TEXT PRIMARY KEY);
               CREATE TABLE host_installations(plugin,generation,online,enabled,grants);
               INSERT INTO host_installations VALUES('plugin','gen',1,1,'["message.group_send"]');
               CREATE TABLE host_cleanup_generations(plugin,generation);
               CREATE TABLE owner_erasures(owner,proof);
               CREATE TABLE host_calls(handle,execution,operation,state,generation,plugin,method);
               INSERT INTO host_calls VALUES('h','turn','call','dispatched','gen','plugin','tool.call');"#,
        )
        .execute(&mut db)
        .await?;
        sqlx::raw_sql(include_str!("../../migrations/0005_effects.sql"))
            .execute(&mut db)
            .await?;
        sqlx::raw_sql(include_str!("../../migrations/0267_plugin_sends.sql"))
            .execute(&mut db)
            .await?;
        sqlx::query("INSERT INTO operations(namespace,operation_id,action,target,payload,state) VALUES('turn','call','external','tool.call','{}','dispatched')")
            .execute(&mut db)
            .await?;
        let call = Call {
            execution: "turn".into(),
            actor: "actor".into(),
            operation: "call".into(),
            open: true,
        };
        let method = "message.send_group";
        let plugin = ("plugin", "gen");
        for (index, key) in ["a", "b"].into_iter().enumerate() {
            let ordinal = next_ordinal(&mut db, &call).await?;
            assert_eq!(ordinal, index as i64);
            let op = format!("plugin-send:{}", hash(&json!(["h", key])));
            sqlx::query("INSERT INTO operations(namespace,operation_id,action,target,payload,state,parent,ordinal) VALUES('turn',?,'external','send','{}','intent','call',?)")
                .bind(&op)
                .bind(ordinal)
                .execute(&mut db)
                .await?;
            sqlx::query("INSERT INTO plugin_sends(execution,operation,digest) VALUES('turn',?,?)")
                .bind(&op)
                .bind(hash(&json!([method,{"text":"hi"}])))
                .execute(&mut db)
                .await?;
            let mut params = json!({"handle":"h","key":key,"text":"hi"});
            let replay = asked(&mut db, plugin, method, &params).await?;
            assert_eq!(replay["operation"], op);
            assert_eq!(replay["go"], false);
            assert!(replay["refused"].is_null());
            params["text"] = json!("changed");
            let conflict = asked(&mut db, plugin, method, &params).await?;
            assert_eq!(conflict["refused"], "idempotency_conflict");
            assert_eq!(conflict["go"], false);
        }
        apply(&mut db, &Change::Recover).await?;
        let failed: i64 =
            sqlx::query_scalar("SELECT count(*) FROM operations WHERE state='failed'")
                .fetch_one(&mut db)
                .await?;
        assert_eq!(failed, 2);

        // A refusal after planning but before handoff is known to be unsent on every read.
        sqlx::raw_sql(
            r#"CREATE TABLE social_parts(namespace,operation_id,child,state,locator);
               CREATE TABLE personal_live_deliveries(namespace,child,event);
               INSERT INTO operations(namespace,operation_id,action,target,payload,state,parent,ordinal)
                 SELECT namespace,'part','external','send_group_msg','{}','intent',operation_id,0
                 FROM operations WHERE parent='call' AND ordinal=0;
               INSERT INTO social_parts SELECT namespace,parent,operation_id,'prepared',NULL FROM operations WHERE operation_id='part';
               UPDATE operations SET state='dispatched',result=NULL WHERE parent='call' AND ordinal=0;"#,
        )
        .execute(&mut db)
        .await?;
        let params = json!({"handle":"h","key":"a","text":"hi"});
        let op = format!("plugin-send:{}", hash(&json!(["h", "a"])));
        assert_eq!(view(&mut db, "turn", &op).await?["status"], "unknown");
        apply(
            &mut db,
            &Change::Refused("turn".into(), op.clone(), "gateway_unavailable".into()),
        )
        .await?;
        let receipt = view(&mut db, "turn", &op).await?;
        assert_eq!(receipt["status"], "failed");
        assert_eq!(receipt["uncertain"], false);
        assert_eq!(receipt["error"], "gateway_unavailable");
        assert_eq!(receipt["parts"][0]["status"], "prepared");
        let replay = asked(&mut db, plugin, method, &params).await?;
        assert_eq!(replay["go"], false);
        assert_eq!(replay["operation"], op);
        assert_eq!(view(&mut db, "turn", &op).await?, receipt);
        Ok(())
    }

    #[test]
    fn a_card_and_a_raw_action_are_read_as_upstream_reads_them() {
        let custom = |url: &str| {
            card(&json!({"url":url,"image":"https://example.invalid/i","title":" two   words "}))
        };
        let made = custom("HTTPS://Example.invalid#part").unwrap();
        assert_eq!(made["data"]["url"], "https://example.invalid/");
        assert_eq!(made["data"]["title"], "two words");
        for closed in [
            "http://127.0.0.1/",
            "http://[::1]/",
            "http://printer.lan/",
            "http://box/",
            "https://a:b@example.com/",
            "file:///etc/hosts",
            "http://10.0.0.1/",
        ] {
            assert!(custom(closed).is_err(), "{closed}");
        }
        assert_eq!(
            card(&json!({"provider":" NetEase ","resource_id":"42"})).unwrap(),
            json!({"type":"music","data":{"type":"163","id":"42"}})
        );
        assert!(card(&json!({"provider":"other","resource_id":"42"})).is_err());

        let say = |name: &str, params: Value| action(&json!({"action":name,"params":params}));
        let (group, id, said, extra) = say(
            "send_msg",
            json!({"group_id":7,"message":"hi","auto_escape":true}),
        )
        .unwrap();
        assert!(group && id == "7" && extra["auto_escape"] == true);
        assert_eq!(said, [json!({"type":"text","data":{"text":"hi"}})]);
        assert!(say("send_msg", json!({"group_id":7,"user_id":8,"message":"hi"})).is_err());
        let quote = json!([{"type":"reply","data":{"id":"1"}},{"type":"text","data":{"text":" "}}]);
        assert!(say("send_group_msg", json!({"group_id":7,"message":quote})).is_err());
        let ban = say("set_group_ban", json!({"group_id":7})).unwrap_err();
        assert_eq!(ban.to_string(), "not_supported");
    }
}
