use super::{
    Change,
    evidence::Source,
    facts::{self, Edit, Subject},
    scope::Reader,
};
use crate::{
    Result,
    runtime::effects,
    store::{Mutation, Store},
    tools::contract::Refusal,
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub async fn perform(store: &Store, exec: &str, actor: &str, op: &str) -> Result<()> {
    store
        .write(Mutation::Memory(Box::new(Change::Tool {
            exec: exec.into(),
            actor: actor.into(),
            op: op.into(),
        })))
        .await?;
    Ok(())
}
/// Where a tool call's evidence comes from; nothing given means the current message.
#[derive(Clone, Debug, Default)]
pub struct Evidence {
    pub event: Option<i64>,
    /// This turn's N-th tool result (upstream tool_N), counted from 1.
    pub tool: Option<u32>,
    pub quote: Option<String>,
}
impl Evidence {
    fn given(&self) -> bool {
        self.event.is_some() || self.tool.is_some() || self.quote.is_some()
    }
}
/// Whom a saved memory is about.
#[derive(Clone, Debug, PartialEq)]
pub enum About {
    Myself,
    Person(String),
    Space(String),
}
/// One save_memory call.
#[derive(Clone, Debug)]
pub struct Save {
    pub content: String,
    pub about: About,
    /// With a person: this person's memory in that group.
    pub group: Option<String>,
    pub kind: String,
    pub importance: Option<i64>,
    pub visibility: Option<String>,
    pub user_requested: bool,
    pub evidence: Evidence,
}
/// One memory call: read a fact, save a new one, or edit one already read.
#[derive(Clone, Debug)]
pub enum Request {
    Read(i64),
    Save(Save),
    Correct {
        fact: i64,
        user_requested: bool,
        content: String,
        evidence: Evidence,
    },
    Invalidate {
        fact: i64,
    },
}
async fn fact(conn: &mut SqliteConnection, number: i64) -> Result<String> {
    Ok(
        sqlx::query_scalar("SELECT id FROM memory_facts WHERE number=?")
            .bind(number)
            .fetch_one(conn)
            .await?,
    )
}
/// The fact a read names, if it is current and this reader may read it. One that does not exist, was
/// withdrawn, has expired or is out of reach is refused alike, by upstream's code.
async fn readable(conn: &mut SqliteConnection, r: &Reader, number: i64) -> Result<String> {
    let id: Option<String> = sqlx::query_scalar("SELECT id FROM retrieval_documents WHERE number=? AND (valid_until IS NULL OR julianday(valid_until)>julianday('now')) AND (? OR scope_type<>'self')")
        .bind(number)
        .bind(crate::settings::get().reflection.self_memory)
        .fetch_optional(&mut *conn)
        .await?;
    if let Some(id) = id
        && !super::scope::visible(conn, r, Some(&id), "", 1)
            .await?
            .is_empty()
    {
        return Ok(id);
    }
    Err(Refusal::new("memory_not_found", "没有这条记忆，或你无权读取它").into())
}
pub(super) async fn original_event(
    conn: &mut SqliteConnection,
    exec: &str,
    op: &str,
    evidence: &Evidence,
) -> Result<Source> {
    let trigger: Option<i64> = sqlx::query_scalar("SELECT source FROM executions WHERE id=?")
        .bind(exec)
        .fetch_one(&mut *conn)
        .await?;
    // A notice is nobody's statement, and what its turn read is none of its recipient's either.
    if crate::runtime::acting::recipient(conn, exec)
        .await?
        .is_some()
    {
        return Err("untrusted_evidence_event".into());
    }
    if let Some(n) = evidence.tool {
        // A turn a message started cites that message; a SELF turn cites what its own tools
        // returned (upstream unsupported_evidence_reference).
        if trigger.is_some() {
            return Err("unsupported_evidence_reference".into());
        }
        return tool_result(conn, exec, op, n, evidence.quote.as_deref()).await;
    }
    if trigger.is_none() {
        return Err("initiative_tool_evidence_required".into());
    }
    let event: i64 = if let Some(id) = evidence.event {
        sqlx::query_scalar("SELECT id FROM events WHERE id=? AND id IN(SELECT source FROM executions WHERE id=? UNION SELECT event FROM main_inputs WHERE execution=?)").bind(id).bind(exec).bind(exec).fetch_one(&mut *conn).await?
    } else {
        sqlx::query_scalar("SELECT source FROM executions WHERE id=? AND source IS NOT NULL")
            .bind(exec)
            .fetch_one(&mut *conn)
            .await?
    };
    let raw: String = sqlx::query_scalar("SELECT e.envelope FROM events e JOIN executions x ON x.id=? JOIN events origin ON origin.id=x.source JOIN persons author ON author.id=e.raw_actor JOIN persons owner ON owner.id=x.original_actor WHERE e.id=? AND coalesce(author.current_root,author.id)=coalesce(owner.current_root,owner.id) AND e.entry_id=origin.entry_id AND e.bot_stage=origin.bot_stage AND json_extract(e.envelope,'$.kind')='message' AND NOT EXISTS(SELECT 1 FROM invalidated_sources WHERE source=e.id)")
        .bind(exec).bind(event).fetch_optional(&mut *conn).await?
        .ok_or("untrusted_trigger_event")?;
    let raw: Value = serde_json::from_str(&raw)?;
    let quote = if let Some(quote) = &evidence.quote {
        quote.clone()
    } else if let Some(text) = raw["text"].as_str() {
        text.to_owned()
    } else {
        raw["segments"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|s| s["type"] == "text")
            .filter_map(|s| s["text"].as_str())
            .collect::<Vec<_>>()
            .join("")
    };
    Ok(Source::Event { id: event, quote })
}
/// The N-th tool result this turn showed the model before the call `op` was made, which must hold
/// `quote` word for word as the model saw it.
async fn tool_result(
    conn: &mut SqliteConnection,
    exec: &str,
    op: &str,
    n: u32,
    quote: Option<&str>,
) -> Result<Source> {
    let quote = quote
        .filter(|q| !q.trim().is_empty())
        .ok_or("initiative_tool_evidence_required")?;
    // Only results paired into an earlier request were seen; a call answered alongside this one
    // was not.
    let row: Option<(String, String, Option<String>)> = sqlx::query_as(
        "SELECT i.operation_id,o.state,i.paired_receipt FROM model_tool_intents i JOIN model_requests r ON r.id=i.logical
         JOIN operations o ON o.namespace=i.execution AND o.operation_id=i.operation_id
         WHERE i.execution=?1 AND i.paired_receipt IS NOT NULL AND r.ordinal<(SELECT q.ordinal FROM model_tool_intents c
           JOIN model_requests q ON q.id=c.logical WHERE c.execution=?1 AND c.operation_id=?2)
         ORDER BY r.ordinal,i.ordinal LIMIT 1 OFFSET ?3",
    )
    .bind(exec)
    .bind(op)
    .bind(i64::from(n) - 1)
    .fetch_optional(&mut *conn)
    .await?;
    let Some((operation, Some(result))) = row
        .filter(|(_, state, _)| state == "confirmed")
        .map(|(operation, _, result)| (operation, result))
    else {
        return Err("unsupported_evidence_reference".into());
    };
    fn texts<'a>(value: &'a Value, out: &mut Vec<&'a str>) {
        match value {
            Value::String(s) => out.push(s),
            Value::Array(items) => items.iter().for_each(|v| texts(v, out)),
            Value::Object(map) => map.values().for_each(|v| texts(v, out)),
            _ => {}
        }
    }
    let value: Value = serde_json::from_str(&result)?;
    let mut found = Vec::new();
    texts(&value, &mut found);
    if !found.iter().any(|s| s.contains(quote)) {
        return Err("evidence_quote_not_in_tool_receipt".into());
    }
    Ok(Source::Tool {
        execution: exec.into(),
        operation,
        quote: quote.into(),
    })
}
/// Whether a model-given space ID names the group this call runs in.
async fn current_group(conn: &mut SqliteConnection, r: &Reader, space: &str) -> Result<bool> {
    Ok(sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM entries d JOIN contact_spaces s ON (d.space=s.space_key OR lower(d.space)=s.id) WHERE d.id=? AND d.scope='group' AND s.id=lower(?))")
        .bind(&r.base.home)
        .bind(space)
        .fetch_one(conn)
        .await?)
}
async fn own(conn: &mut SqliteConnection, r: &Reader, person: &str) -> Result<bool> {
    let root: Option<String> =
        sqlx::query_scalar("SELECT coalesce(current_root,id) FROM persons WHERE id=?")
            .bind(person)
            .fetch_optional(conn)
            .await?;
    Ok(root.as_deref() == Some(r.root.as_str()))
}
// A model claim can carry an explicit request only on the original person's live turn.
// Scope and the original evidence are checked independently of this flag.
async fn requested(
    conn: &mut SqliteConnection,
    r: &Reader,
    exec: &str,
    flag: bool,
) -> Result<bool> {
    if !flag || r.myself || r.delegated {
        return Ok(false);
    }
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM executions x JOIN events e ON e.id=x.source
         JOIN persons p ON p.id=e.raw_actor WHERE x.id=? AND x.source_occurrence IS NULL
         AND coalesce(p.current_root,p.id)=? AND json_extract(e.envelope,'$.kind')='message')",
    )
    .bind(exec)
    .bind(&r.root)
    .fetch_one(conn)
    .await?)
}
async fn save(
    conn: &mut SqliteConnection,
    r: &Reader,
    exec: &str,
    op: &str,
    s: &Save,
) -> Result<Value> {
    // A1 save_memory: the key and category are the kind, prefixed for SELF.
    let label = if s.about == About::Myself {
        format!("self_{}", s.kind)
    } else {
        s.kind.clone()
    };
    let metadata = super::metadata::Patch {
        memory_key: Some(label.clone()),
        category: Some(label.clone()),
        kind: Some(s.kind.clone()),
        importance: s.importance,
        ..Default::default()
    };
    let body = super::metadata::normalize(&s.content);
    if body.is_empty() {
        return Err("memory_content_key_and_category_required".into());
    }
    if r.myself && (s.about != About::Myself || s.group.is_some()) {
        return Err("memory_target_scope_mismatch".into());
    }
    let subject = match (&s.about, &s.group) {
        (About::Space(space), None) => {
            if !current_group(conn, r, space).await? {
                return Err("target_not_available_in_current_event".into());
            }
            let claim = super::attribution::Claim {
                subject: super::attribution::Reference::Group,
                explicit: false,
                content: &body,
                evidence: &s.evidence,
            };
            return super::attribution::apply(conn, r, exec, op, claim, metadata).await;
        }
        (About::Person(person), Some(space)) => {
            if !current_group(conn, r, space).await? {
                return Err("target_not_available_in_current_event".into());
            }
            let subject = if own(conn, r, person).await? {
                super::attribution::Reference::Speaker
            } else {
                super::attribution::Reference::Member(person.clone())
            };
            let claim = super::attribution::Claim {
                subject,
                explicit: requested(conn, r, exec, s.user_requested).await?,
                content: &body,
                evidence: &s.evidence,
            };
            return super::attribution::apply(conn, r, exec, op, claim, metadata).await;
        }
        (About::Person(person), None) => {
            // Outside a group the main loop writes only the speaker's own person facts.
            if !own(conn, r, person).await? {
                return Err("memory_target_scope_mismatch".into());
            }
            Subject {
                kind: "person".into(),
                person: Some(r.base.subject.clone()),
                space: None,
                entry: None,
                visibility: None,
            }
        }
        (About::Myself, None) => {
            let scope: String = sqlx::query_scalar("SELECT scope FROM entries WHERE id=?")
                .bind(&r.base.home)
                .fetch_one(&mut *conn)
                .await?;
            let global = s.visibility.as_deref() == Some("global");
            Subject {
                kind: "self".into(),
                person: None,
                space: None,
                entry: (!global).then(|| r.base.home.clone()),
                visibility: Some(if global { "global".into() } else { scope }),
            }
        }
        (About::Space(_) | About::Myself, Some(_)) => {
            return Err("memory_target_scope_mismatch".into());
        }
    };
    let edit = Edit::Add {
        subject,
        fact_key: label,
        body,
        confidence: None,
        evidence: vec![original_event(conn, exec, op, &s.evidence).await?],
        metadata: Some(metadata),
    };
    let explicit =
        matches!(s.about, About::Person(_)) && requested(conn, r, exec, s.user_requested).await?;
    commit(conn, r, exec, op, &edit, explicit).await
}
fn worded(source: &Source) -> bool {
    matches!(source, Source::Event { quote, .. } if !quote.trim().is_empty())
}
pub(super) async fn commit(
    conn: &mut SqliteConnection,
    r: &Reader,
    exec: &str,
    op: &str,
    edit: &Edit,
    explicit: bool,
) -> Result<Value> {
    let last: i64 = sqlx::query_scalar("SELECT coalesce(max(id),0) FROM memory_evidence")
        .fetch_one(&mut *conn)
        .await?;
    let mut receipt = facts::edit(conn, r, exec, &r.actor, op, edit, false).await?;
    let id = receipt["fact"].as_str().ok_or("fact receipt missing")?;
    // A correction changes the current basis without rewriting the author's past evidence.
    if explicit {
        sqlx::query(
            "INSERT INTO memory_attributions(fact,authority) VALUES(?,'explicit')
                     ON CONFLICT(fact) DO UPDATE SET authority='explicit'",
        )
        .bind(id)
        .execute(&mut *conn)
        .await?;
        sqlx::query("UPDATE memory_evidence SET attribution='explicit' WHERE fact=? AND id>?")
            .bind(id)
            .bind(last)
            .execute(&mut *conn)
            .await?;
    } else if matches!(edit, Edit::Correct { .. }) {
        sqlx::query("DELETE FROM memory_attributions WHERE fact=? AND authority='explicit' AND supersedes IS NULL")
            .bind(id)
            .execute(&mut *conn)
            .await?;
    }
    let number: i64 = sqlx::query_scalar("SELECT number FROM memory_facts WHERE id=?")
        .bind(id)
        .fetch_one(&mut *conn)
        .await?;
    bind_sources(conn, exec, id).await?;
    receipt["fact_id"] = json!(number);
    Ok(receipt)
}
async fn act(
    conn: &mut SqliteConnection,
    r: &Reader,
    exec: &str,
    op: &str,
    change: &Request,
) -> Result<Value> {
    let (number, edit) = match change {
        Request::Read(number) => {
            let id = readable(conn, r, *number).await?;
            let value = facts::read(conn, r, Some(&id), "", 1, false, false).await?;
            let row = &value["items"][0];
            sqlx::query("INSERT INTO memory_paid_reads VALUES(?,?,?,?) ON CONFLICT(execution,fact) DO UPDATE SET revision=excluded.revision,proof=excluded.proof").bind(exec).bind(&id).bind(row["revision"].as_i64()).bind(row["proof"].as_str()).execute(&mut *conn).await?;
            bind_sources(conn, exec, &id).await?;
            // The proof stays with the paid read; the model sees the row a search shows, with the excerpts
            // this chat may show and a count of the rest, never a row's ID, author or text beyond that (#692).
            let mut memory = super::search_tool::memory(conn, &id).await?;
            let (shown, hidden) = shown_evidence(conn, r, &id).await?;
            memory["evidence"] = json!(shown);
            if hidden > 0 {
                memory["evidence_hidden"] = json!(hidden);
            }
            return Ok(json!({"memories":[memory]}));
        }
        Request::Save(s) => return save(conn, r, exec, op, s).await,
        Request::Correct { fact, .. } | Request::Invalidate { fact } => (*fact, change),
    };
    let id = fact(conn, number).await?;
    let (revision, proof) = sqlx::query_as::<_, (i64, String)>(
        "SELECT revision,proof FROM memory_paid_reads WHERE execution=? AND fact=?",
    )
    .bind(exec)
    .bind(&id)
    .fetch_one(&mut *conn)
    .await
    .map_err(|_| "read the original fact before changing it")?;
    let edit = match edit {
        Request::Correct {
            content, evidence, ..
        } => Edit::Correct {
            fact: id,
            revision,
            proof,
            body: content.clone(),
            confidence: None,
            metadata: Some(super::metadata::Patch::default()),
            // Omitted evidence is the current message, as for a new memory; a turn with no message
            // of its own, or one without words, corrects without adding any.
            evidence: match original_event(conn, exec, op, evidence).await {
                Ok(source) if evidence.given() || worded(&source) => vec![source],
                Err(e) if evidence.given() => return Err(e),
                _ => vec![],
            },
        },
        _ => Edit::Retract {
            fact: id,
            revision,
            proof,
        },
    };
    let explicit = match change {
        Request::Correct { user_requested, .. } => {
            requested(conn, r, exec, *user_requested).await?
        }
        _ => false,
    };
    commit(conn, r, exec, op, &edit, explicit).await
}
/// A fact read's result as the model reads it again when its turn is replayed. A receipt paired before fact
/// reads were projected (#692) still holds the read's proof and every readable row: both go, and the excerpts
/// this chat may show now, with the count of the rest, take their place. Every other receipt is unchanged.
pub(crate) async fn replayed(
    conn: &mut SqliteConnection,
    exec: &str,
    op: &str,
    receipt: &str,
) -> Result<Option<String>> {
    if !receipt.contains("\"proof\"") && !receipt.contains("\"readable_evidence\"") {
        return Ok(None);
    }
    let Ok(Value::Object(mut fields)) = serde_json::from_str::<Value>(receipt) else {
        return Ok(None);
    };
    let call: Option<(String, String, String)> = sqlx::query_as("SELECT o.target,o.payload,coalesce(x.original_actor,x.origin) FROM operations o
        JOIN executions x ON x.id=o.namespace WHERE o.namespace=? AND o.operation_id=? AND o.action='external'")
        .bind(exec).bind(op).fetch_optional(&mut *conn).await?;
    let Some((target, payload, actor)) = call else {
        return Ok(None);
    };
    let Ok(crate::tools::lower::Request::Memory(Request::Read(number))) =
        crate::tools::lower::stored(&target, &payload)
    else {
        return Ok(None);
    };
    for key in ["proof", "readable_evidence", "evidence", "evidence_hidden"] {
        fields.remove(key);
    }
    // A fact erased or forgotten since shows no excerpt at all; the receipt itself was scrubbed with it.
    if let Some(id) = sqlx::query_scalar::<_, String>(
        "SELECT id FROM memory_facts WHERE number=? AND status<>'erased'",
    )
    .bind(number)
    .fetch_optional(&mut *conn)
    .await?
    {
        // A reader no longer authorised for this turn reads the fact with no excerpt, rather than failing it.
        let Ok(reader) = Reader::at(conn, exec, &actor, false, false).await else {
            return Ok(Some(Value::Object(fields).to_string()));
        };
        let (shown, hidden) = shown_evidence(conn, &reader, &id).await?;
        fields.insert("evidence".into(), json!(shown));
        if hidden > 0 {
            fields.insert("evidence_hidden".into(), json!(hidden));
        }
    }
    Ok(Some(Value::Object(fields).to_string()))
}
/// The evidence a fact read shows in this chat: each readable event row from a group, and, in a private chat,
/// one this chat's counterpart wrote in a private chat with the same person, both as recorded; by event.
/// Every other row is only counted.
async fn shown_evidence(
    conn: &mut SqliteConnection,
    r: &Reader,
    id: &str,
) -> Result<(Vec<Value>, i64)> {
    let readable = super::evidence::readable(conn, r, &r.actor, id, false).await?;
    let total: i64 = sqlx::query_scalar(
        "SELECT count(*) FROM memory_evidence WHERE fact=? AND quote IS NOT NULL",
    )
    .bind(id)
    .fetch_one(&mut *conn)
    .await?;
    // A private chat's counterpart as recorded: a row is judged by whom it belonged to when written, so a
    // merge since shows no one the chat another person had then.
    const PLACE: &str = "SELECT n.scope,n.space,s.original_person FROM entries n LEFT JOIN assignments s ON s.id=n.actor_stage WHERE n.id=?";
    let home: (String, Option<String>, Option<String>) = sqlx::query_as(PLACE)
        .bind(&r.base.home)
        .fetch_one(&mut *conn)
        .await?;
    let mut shown = vec![];
    for item in readable.iter().filter(|e| e["kind"] == "event") {
        let row: Option<(i64, String, Option<String>)> = sqlx::query_as(
            "SELECT event,entry,author FROM memory_evidence WHERE id=? AND event IS NOT NULL",
        )
        .bind(item["id"].as_i64())
        .fetch_optional(&mut *conn)
        .await?;
        let Some((event, entry, author)) = row else {
            continue;
        };
        let at: (String, Option<String>, Option<String>) = sqlx::query_as(PLACE)
            .bind(&entry)
            .fetch_one(&mut *conn)
            .await?;
        // `readable` kept only the rows of conversations this reader may read, so a direct event of any
        // of those groups is shown wherever the read runs.
        let fits = match (home.0.as_str(), at.0.as_str()) {
            (_, "group") => true,
            ("private", "private") => at.2.is_some() && at.2 == home.2 && author == home.2,
            _ => false,
        };
        if fits {
            shown.push((event, item["quote"].clone()));
        }
    }
    shown.sort_by_key(|(event, _)| *event);
    let hidden = total - shown.len() as i64;
    Ok((
        shown
            .into_iter()
            .map(|(event, excerpt)| json!({"event_id":event,"excerpt":excerpt}))
            .collect(),
        hidden,
    ))
}
/// Bind a fact to the execution that read it. Its sources become the execution's dependencies: the erase
/// trigger's set (0015), its evidence events and, for each execution behind its evidence or behind any of its
/// versions, that execution's source and dependencies as they are now. The fact and the version read are
/// recorded too (`memory_reads`), so an erasure that reaches the fact another way, by forgetting its person or
/// through an event its writer depends on later, also cleans what this execution kept.
pub(super) async fn bind_sources(
    conn: &mut SqliteConnection,
    exec: &str,
    fact: &str,
) -> Result<()> {
    sqlx::query("INSERT OR IGNORE INTO memory_reads(fact,revision,execution) SELECT id,revision,?1 FROM memory_facts WHERE id=?2")
        .bind(exec).bind(fact).execute(&mut *conn).await?;
    sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) SELECT ?1,e.id FROM events e WHERE e.id IN(SELECT event FROM memory_evidence WHERE fact=?2
      UNION SELECT x.source FROM executions x WHERE x.id IN(SELECT origin_execution FROM memory_evidence WHERE fact=?2 UNION SELECT execution FROM memory_versions WHERE fact=?2)
      UNION SELECT d.event FROM main_dependencies d WHERE d.execution IN(SELECT origin_execution FROM memory_evidence WHERE fact=?2 UNION SELECT execution FROM memory_versions WHERE fact=?2))
      AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=e.id)").bind(exec).bind(fact).execute(conn).await?;
    Ok(())
}
pub async fn apply(
    conn: &mut SqliteConnection,
    exec: &str,
    actor: &str,
    op: &str,
) -> Result<Value> {
    effects::authorize(conn, exec, actor, false).await?;
    let row=sqlx::query("SELECT state,target,payload FROM operations WHERE namespace=? AND operation_id=? AND action='external'").bind(exec).bind(op).fetch_one(&mut *conn).await?;
    if row.try_get::<String, _>("state")? != "intent" {
        return effects::receipt(conn, exec, op).await;
    }
    let reader = Reader::at(conn, exec, actor, false, true).await?;
    sqlx::query("SAVEPOINT memory_tool")
        .execute(&mut *conn)
        .await?;
    let result = match crate::tools::lower::stored(row.try_get("target")?, row.try_get("payload")?)?
    {
        crate::tools::lower::Request::Memory(request) => {
            act(conn, &reader, exec, op, &request).await
        }
        _ => Err("operation is not a memory call".into()),
    };
    let (state, out) = match result {
        Ok(v) => ("confirmed", v),
        Err(e) => {
            sqlx::query("ROLLBACK TO memory_tool")
                .execute(&mut *conn)
                .await?;
            let out = match e.downcast_ref::<Refusal>() {
                Some(refusal) => json!({"error":refusal.error,"message":refusal.message}),
                None => json!({"error":e.to_string()}),
            };
            ("failed", out)
        }
    };
    sqlx::query("RELEASE memory_tool")
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE operations SET state=?,result=? WHERE namespace=? AND operation_id=? AND state='intent'").bind(state).bind(out.to_string()).bind(exec).bind(op).execute(&mut *conn).await?;
    effects::receipt(conn, exec, op).await
}
