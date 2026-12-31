use super::{
    Change,
    evidence::Source,
    facts::{self, Edit, Subject},
    scope::Reader,
};
use crate::{
    Result,
    gateway::qq,
    ingress::admit,
    runtime::effects,
    store::{Mutation, Store},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::time::Duration;
fn words(text: &str) -> (&str, &str) {
    text.trim()
        .split_once(char::is_whitespace)
        .map(|(a, b)| (a, b.trim()))
        .unwrap_or((text.trim(), ""))
}
/// The plain fact commands. A typed message goes straight to them; Yuki's own call comes by `asked`.
pub(crate) const FACTS: [&str; 8] = [
    "show",
    "evidence",
    "add",
    "correct",
    "update",
    "delete",
    "invalidate",
    "restore",
];

/// The message a command is asked in.
struct Asked<'a> {
    event: i64,
    /// Once for each command.
    key: &'a str,
    /// Its text when the command is not written in it: that is then the evidence, as it stands.
    text: Option<&'a str>,
}
impl Asked<'_> {
    fn evidence(&self, written: &str) -> Vec<Source> {
        vec![Source::Event {
            id: self.event,
            quote: self.text.unwrap_or(written).into(),
        }]
    }
}

/// The same command when Yuki runs it for the person whose message she answers.
pub(crate) async fn asked(
    conn: &mut SqliteConnection,
    (event, key): (i64, &str),
    exec: &str,
    actor: &str,
    raw: &str,
) -> Result<Value> {
    let envelope: Option<String> = sqlx::query_scalar("SELECT envelope FROM events WHERE id=?")
        .bind(event)
        .fetch_optional(&mut *conn)
        .await?;
    let text = envelope
        .map(|envelope| crate::runtime::main::event_text(&envelope))
        .transpose()?
        .unwrap_or_default();
    let asked = Asked {
        event,
        key,
        text: Some(&text),
    };
    let found = command(conn, &asked, exec, actor, raw, true).await?;
    for fact in found["items"].as_array().into_iter().flatten() {
        if let Some(id) = fact["fact"].as_str() {
            super::tools::bind_sources(conn, exec, id).await?;
        }
    }
    Ok(found)
}

async fn command(
    conn: &mut SqliteConnection,
    asked: &Asked<'_>,
    exec: &str,
    actor: &str,
    raw: &str,
    admin: bool,
) -> Result<Value> {
    let (op, args) = words(raw);
    let managing = admin;
    // Anyone uses the management form for their own memory, as in Yuki 4.2.1; it reaches further only
    // for an administrator.
    let admin = admin
        && sqlx::query_scalar::<_, bool>("SELECT EXISTS(SELECT 1 FROM persons p JOIN persons r ON r.id=coalesce(p.current_root,p.id) WHERE p.id=? AND p.enabled AND r.enabled AND r.admin)")
            .bind(actor)
            .fetch_one(&mut *conn)
            .await?;
    let reader = Reader::at(conn, exec, actor, admin, true).await?;
    // `user <Person ID>` before the rest names whose memory it is, as upstream's scoped_target.
    let (named, rest) = words(args);
    let (target, args) = if named.eq_ignore_ascii_case("user") && !words(rest).0.is_empty() {
        if !managing {
            return Err("forbidden".into());
        }
        let (person, rest) = words(rest);
        let person = person.to_ascii_lowercase();
        crate::host::personal::credentials::uuid(&person)?;
        (
            Some(subject(conn, &reader.root, admin, Some(&person)).await?),
            rest,
        )
    } else {
        (None, args)
    };
    // A listing names a fact by its number as well as its ID.
    let (first, following) = words(args);
    let numbered = if op != "add" && first.bytes().all(|b| b.is_ascii_digit()) {
        sqlx::query_scalar::<_, String>("SELECT id FROM memory_facts WHERE number=?")
            .bind(first.parse::<i64>().unwrap_or(0))
            .fetch_optional(&mut *conn)
            .await?
            .map(|id| format!("{id} {following}"))
    } else {
        None
    };
    let args = numbered.as_deref().unwrap_or(args).trim();
    if let Some(target) = target.as_deref().filter(|_| op != "add") {
        let theirs: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM memory_facts f JOIN persons p ON p.id=f.person
             WHERE f.id=? AND coalesce(p.current_root,p.id)=?)",
        )
        .bind(words(args).0)
        .bind(target)
        .fetch_one(&mut *conn)
        .await?;
        if !theirs {
            return Err("not_found".into());
        }
    }
    if matches!(op, "" | "list" | "show" | "evidence") {
        let id = if matches!(op, "show" | "evidence") {
            if args.is_empty() {
                return Err(crate::refused("需要原事實 ID"));
            }
            Some(args)
        } else {
            None
        };
        return facts::read(conn, &reader, id, "", 10, op == "evidence", true).await;
    }
    let edit = match op {
        "add" => {
            if args.is_empty() {
                return Err(crate::refused("需要事實內容"));
            }
            Edit::Add {
                metadata: None,
                subject: Subject {
                    kind: "person".into(),
                    person: Some(target.unwrap_or_else(|| reader.base.subject.clone())),
                    space: None,
                    visibility: None,
                    entry: None,
                },
                fact_key: "explicit".into(),
                body: args.into(),
                confidence: None,
                evidence: asked.evidence(args),
            }
        }
        "update" | "correct" | "delete" | "invalidate" | "restore" => {
            let (id, body) = words(args);
            let read = facts::read(conn, &reader, Some(id), "", 1, false, true).await?;
            let row = &read["items"][0];
            let revision = row["revision"].as_i64().ok_or("missing fact revision")?;
            let proof = row["proof"]
                .as_str()
                .ok_or("missing evidence binding")?
                .into();
            if matches!(op, "delete" | "invalidate") {
                Edit::Retract {
                    fact: id.into(),
                    revision,
                    proof,
                }
            } else if op == "restore" {
                Edit::Restore {
                    fact: id.into(),
                    revision,
                    proof,
                    evidence: asked.evidence(raw),
                }
            } else {
                Edit::Correct {
                    metadata: None,
                    fact: id.into(),
                    revision,
                    proof,
                    body: body.into(),
                    confidence: None,
                    evidence: asked.evidence(body),
                }
            }
        }
        _ => {
            return Err(crate::refused(
                "支援 list、show、evidence、add、correct、update、delete、invalidate、restore",
            ));
        }
    };
    facts::edit(conn, &reader, exec, actor, asked.key, &edit, true).await
}
/// Reads of the memory family beyond the plain fact commands.
pub(crate) const MORE: [&str; 6] = [
    "list",
    "search",
    "history",
    "explain",
    "conflicts",
    "index status",
];

/// The subject a listing asked for: none for all people.
async fn subject(
    conn: &mut SqliteConnection,
    root: &str,
    admin: bool,
    asked: Option<&str>,
) -> Result<String> {
    let Some(person) = asked else {
        return Ok(root.to_owned());
    };
    let found: String =
        sqlx::query_scalar("SELECT coalesce(current_root,id) FROM persons WHERE id=?")
            .bind(person)
            .fetch_optional(conn)
            .await?
            .ok_or("not_found")?;
    if found != root && !admin {
        return Err("forbidden".into());
    }
    Ok(found)
}

pub(crate) async fn more(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    root: &str,
    admin: bool,
    name: &str,
    rest: &str,
) -> Result<Value> {
    let mut given = rest.split_whitespace();
    match name {
        "index status" => {
            let (active, total): (i64, i64) = sqlx::query_as(
                "SELECT count(*) FILTER(WHERE status='active'),count(*) FROM memory_facts",
            )
            .fetch_one(conn)
            .await?;
            return Ok(
                json!({"active_facts":active,"facts":total,"index":"committed with each fact"}),
            );
        }
        "list" | "search" | "conflicts" => {
            let (mut everyone, mut space, mut date, mut before) = (false, None, None, None);
            let mut person = None;
            let mut text = String::new();
            if name == "search" {
                match (given.next(), given.next()) {
                    (Some("person"), Some(id)) => person = Some(id),
                    (Some("group"), Some(id)) => space = Some(id),
                    _ => return Err("validation_error".into()),
                }
                text = given.collect::<Vec<_>>().join(" ");
                if text.is_empty() {
                    return Err("validation_error".into());
                }
            } else {
                while let Some(word) = given.next() {
                    match word {
                        "all" if name == "list" => everyone = true,
                        "user" => person = Some(given.next().ok_or("validation_error")?),
                        "before" => {
                            before = Some(
                                given
                                    .next()
                                    .and_then(|n| n.parse::<i64>().ok())
                                    .ok_or("validation_error")?,
                            )
                        }
                        day if day.len() == 10 && day.as_bytes()[4] == b'-' => date = Some(day),
                        _ => return Err("validation_error".into()),
                    }
                }
            }
            if (everyone || space.is_some()) && !admin {
                return Err("forbidden".into());
            }
            let owner = subject(conn, root, admin, person).await?;
            let rows = sqlx::query(
                "SELECT f.number,f.id,f.kind,s.status,v.body,v.created_at FROM memory_facts f
                 JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
                 JOIN memory_fact_states s ON s.id=f.id LEFT JOIN persons p ON p.id=f.person
                 WHERE v.body IS NOT NULL AND CASE WHEN ?1 THEN f.kind!='self' WHEN ?2 IS NOT NULL THEN f.kind='group' AND f.space=?2
                   ELSE f.kind='person' AND coalesce(p.current_root,p.id)=?3 END
                  AND CASE WHEN ?4 THEN s.conflict_state='contested' ELSE f.status='active' END
                  AND (?5 IS NULL OR date(v.created_at)=?5) AND (?6 IS NULL OR f.number<?6)
                  AND instr(lower(v.body),lower(?7))>0
                 ORDER BY f.number DESC LIMIT 20",
            )
            .bind(everyone)
            .bind(space)
            .bind(&owner)
            .bind(name == "conflicts")
            .bind(date)
            .bind(before)
            .bind(&text)
            .fetch_all(&mut *conn)
            .await?;
            let mut items = Vec::new();
            for row in rows {
                let id: String = row.try_get("id")?;
                super::tools::bind_sources(conn, exec, &id).await?;
                items.push(json!({"number":row.try_get::<i64,_>("number")?,"fact":id,"kind":row.try_get::<String,_>("kind")?,
                    "status":row.try_get::<String,_>("status")?,"body":row.try_get::<String,_>("body")?,
                    "updated_at":row.try_get::<String,_>("created_at")?}));
            }
            return Ok(json!({"items":items}));
        }
        "history" | "explain" => {}
        _ => return Err("operation_unavailable".into()),
    }
    let asked = given.next().ok_or("validation_error")?;
    let row = sqlx::query(
        "SELECT f.id,f.number,f.kind,s.status,s.conflict_state,coalesce(p.current_root,p.id) AS owner FROM memory_facts f
         JOIN memory_fact_states s ON s.id=f.id LEFT JOIN persons p ON p.id=f.person WHERE f.id=?1 OR f.number=?2",
    )
    .bind(asked)
    .bind(asked.parse::<i64>().ok())
    .fetch_optional(&mut *conn)
    .await?
    .ok_or("not_found")?;
    let id: String = row.try_get("id")?;
    let kind: String = row.try_get("kind")?;
    if kind == "self"
        || (!admin && (kind != "person" || row.try_get::<Option<&str>, _>("owner")? != Some(root)))
    {
        return Err("not_found".into());
    }
    super::tools::bind_sources(conn, exec, &id).await?;
    let mut out = json!({"fact":id,"number":row.try_get::<i64,_>("number")?,
        "status":row.try_get::<String,_>("status")?,"conflict":row.try_get::<String,_>("conflict_state")?});
    if name == "explain" {
        let reader = Reader::at(conn, exec, actor, admin, false).await?;
        let read = facts::read(conn, &reader, Some(&id), "", 1, true, true).await?;
        out["memory"] = read["items"][0].clone();
        return Ok(out);
    }
    let versions = sqlx::query(
        "SELECT revision,body,created_at FROM memory_versions WHERE fact=? ORDER BY revision DESC LIMIT 20",
    )
    .bind(&id)
    .fetch_all(conn)
    .await?;
    out["versions"] = versions
        .iter()
        .map(|v| {
            Ok(json!({"revision":v.try_get::<i64,_>("revision")?,"body":v.try_get::<Option<String>,_>("body")?,
                "created_at":v.try_get::<String,_>("created_at")?}))
        })
        .collect::<Result<Vec<_>>>()?
        .into();
    Ok(out)
}

pub async fn route(conn: &mut SqliteConnection, event: i64, frame: &admit::Frame) -> Result<bool> {
    let text = frame.text.clone().unwrap_or_else(|| {
        frame
            .segments
            .iter()
            .filter_map(|s| {
                if let admit::Segment::Text { text } = s {
                    Some(text.as_str())
                } else {
                    None
                }
            })
            .collect()
    });
    let (ai, rest) = words(&text);
    if !ai.eq_ignore_ascii_case("/ai") {
        return Ok(false);
    }
    let (first, rest) = words(rest);
    let (name, raw, admin) = if first.eq_ignore_ascii_case("admin") {
        let (n, r) = words(rest);
        (n, r, true)
    } else {
        (first, rest, false)
    };
    if !name.eq_ignore_ascii_case("memory") {
        return Ok(false);
    }
    // The rest of the family, and a filtered list, belong to the management commands.
    let (op, args) = words(raw);
    if !matches!(
        op,
        "" | "list"
            | "show"
            | "evidence"
            | "add"
            | "correct"
            | "update"
            | "delete"
            | "invalidate"
            | "restore"
    ) || (op == "list" && !args.is_empty())
    {
        return Ok(false);
    }
    if sqlx::query_scalar::<_, bool>(
        "SELECT EXISTS(SELECT 1 FROM memory_command_events WHERE event=?)",
    )
    .bind(event)
    .fetch_one(&mut *conn)
    .await?
    {
        return Ok(true);
    }
    let claim = admit::claim(conn, event).await?;
    let exec = claim["execution"]
        .as_str()
        .ok_or("missing memory source execution")?;
    let (actor, entry): (String, String) = sqlx::query_as(
        "SELECT e.raw_actor,d.scope FROM events e JOIN entries d ON d.id=e.entry_id WHERE e.id=?",
    )
    .bind(event)
    .fetch_one(&mut *conn)
    .await?;
    sqlx::query("SAVEPOINT memory_command")
        .execute(&mut *conn)
        .await?;
    let asked = Asked {
        event,
        key: &format!("memory-command:{event}"),
        text: None,
    };
    let result = command(conn, &asked, exec, &actor, raw, admin).await;
    let text = match result {
        Ok(_) if entry == "group" => "記憶操作已處理，請在私聊查看本人可讀的內容。".to_owned(),
        Ok(v) => {
            // A private control result inherits the selected facts' sources before its
            // durable send is created. Erasure between this read and dispatch closes the fence.
            for fact in v["items"].as_array().into_iter().flatten() {
                if let Some(id) = fact["fact"].as_str() {
                    super::tools::bind_sources(conn, exec, id).await?;
                }
            }
            v.to_string()
        }
        Err(_) => {
            sqlx::query("ROLLBACK TO memory_command")
                .execute(&mut *conn)
                .await?;
            "此操作無法使用，請核對原 ID、參數及目前權限。".into()
        }
    };
    sqlx::query("RELEASE memory_command")
        .execute(&mut *conn)
        .await?;
    effects::apply(
        conn,
        &effects::Action::Intent {
            execution: exec.into(),
            actor: actor.clone(),
            id: format!("memory-reply:{event}"),
            action: effects::Operation::External,
            target: "send".into(),
            payload: json!({"text":text}).to_string(),
            parent: None,
            ordinal: None,
        },
    )
    .await?;
    sqlx::query("INSERT INTO memory_command_events(event,execution) VALUES(?,?)")
        .bind(event)
        .bind(exec)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE executions SET state='completed' WHERE id=?")
        .bind(exec)
        .execute(conn)
        .await?;
    Ok(true)
}
pub async fn deliver(store: Store, qq: qq::Hub) {
    let mut tick = tokio::time::interval(Duration::from_millis(250));
    loop {
        tick.tick().await;
        let rows=sqlx::query("SELECT c.event,c.execution,e.raw_actor FROM memory_command_events c JOIN events e ON e.id=c.event WHERE c.reply_state IS NULL AND EXISTS(SELECT 1 FROM operations o WHERE o.namespace=c.execution AND o.operation_id='memory-reply:'||c.event) AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id OR i.source IN(SELECT event FROM main_dependencies WHERE execution=c.execution)) ORDER BY c.event LIMIT 32").fetch_all(store.readers()).await;
        let Ok(rows) = rows else {
            continue;
        };
        for row in rows {
            let (event, exec, actor): (i64, String, String) = (row.get(0), row.get(1), row.get(2));
            let id = format!("memory-reply:{event}");
            let delivery = async {
                if let Some(host) = &store.host
                    && let Some(r) = host.deliver(&store, &exec, &actor, &id).await?
                {
                    return Ok(r);
                }
                crate::social::deliver(&store, &qq, &exec, &id, &actor).await
            };
            // How a reply is split is a setting of who asked and of their group.
            let scope = match store.readers().acquire().await {
                Ok(mut reader) => crate::settings::stored::scope(&mut reader, &exec).await,
                Err(error) => Err(error.into()),
            };
            let delivery = match scope {
                Ok(scope) => crate::settings::stored::within(scope, delivery).await,
                Err(error) => Err(error),
            };
            if let Ok(r) = delivery
                && let Some(state @ ("unknown" | "failed" | "confirmed")) = r["state"].as_str()
            {
                let _ = store
                    .write(Mutation::Memory(Box::new(Change::Reported(
                        event,
                        state.into(),
                    ))))
                    .await;
            }
        }
    }
}
