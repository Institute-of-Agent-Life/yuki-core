//! Client 21 changes run under the primary writer's transaction after entry authentication.
use super::{
    credentials::{self, Principal},
    receipts, work,
};
use crate::{
    Result,
    identity::{assignment, entry, new_id},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

pub(super) struct Mutation<'a> {
    who: &'a Principal,
    request: &'a str,
    kind: &'static str,
    target: &'a str,
    digest: String,
}

impl<'a> Mutation<'a> {
    pub(super) fn new(
        who: &'a Principal,
        request: &'a str,
        kind: &'static str,
        target: &'a str,
        body: Value,
    ) -> Result<Self> {
        credentials::uuid(request)?;
        credentials::uuid(target)?;
        Ok(Self {
            who,
            request,
            kind,
            target,
            digest: credentials::fingerprint(kind, target, &body),
        })
    }

    pub(super) async fn previous(&self, db: &mut SqliteConnection) -> Result<Option<Value>> {
        let Some(row) = receipts::before_mutation(db, self.who, self.request).await? else {
            return Ok(None);
        };
        if row.get::<&str, _>("digest") != self.digest {
            return Err("request_conflict".into());
        }
        let mut result: Value = serde_json::from_str(row.try_get("result")?)?;
        if result.as_object().is_none_or(|map| map.is_empty()) {
            return Err("source_erased".into());
        }
        result["replay"] = json!(true);
        Ok(Some(result))
    }

    pub(super) async fn record(
        &self,
        db: &mut SqliteConnection,
        event: i64,
        mut result: Value,
    ) -> Result<Value> {
        result["replay"] = json!(false);
        sqlx::query("INSERT INTO personal_receipts VALUES(?,?,?,?,?,?,?,?)")
            .bind(&self.who.request_person)
            .bind(self.who.request_scope())
            .bind(self.request)
            .bind(self.kind)
            .bind(self.target)
            .bind(&self.digest)
            .bind(result.to_string())
            .bind(event)
            .execute(db)
            .await?;
        Ok(result)
    }
}

pub(super) async fn delete(
    db: &mut SqliteConnection,
    who: &Principal,
    id: &str,
    request: &str,
) -> Result<Value> {
    let op = Mutation::new(who, request, "client.delete", id, json!({}))?;
    let (purpose, revoked): (String, Option<i64>) = sqlx::query_as(
        "SELECT d.purpose,d.revoked FROM personal_devices d JOIN device_origins x ON x.device_id=d.id
         JOIN persons p ON p.id=x.original_person AND p.enabled
         WHERE d.id=? AND coalesce(p.current_root,p.id)=?")
        .bind(id).bind(&who.root).fetch_optional(&mut *db).await?.ok_or("not_found")?;
    if let Some(result) = op.previous(db).await? {
        return Ok(result);
    }
    if purpose != "chat" || revoked.is_none() {
        return Err("precondition_failed".into());
    }
    // Native receipts have restrictive foreign keys to this identity. Remove the label and verifier,
    // keeping only an unredeemable tombstone. Token lookups require a SHA-256 and an unrevoked row.
    sqlx::query_scalar::<_,String>(
        "UPDATE personal_devices SET token_hash='deleted:'||id,label=''
         WHERE id=? AND NOT EXISTS(SELECT 1 FROM deleted_chat_devices WHERE device=personal_devices.id)
         RETURNING id")
        .bind(id).fetch_optional(&mut *db).await?.ok_or("not_found")?;
    sqlx::query("INSERT INTO deleted_chat_devices VALUES(?,?)")
        .bind(id)
        .bind(credentials::now()?)
        .execute(&mut *db)
        .await?;
    let event = work::action_event(db, who, request, op.kind).await?;
    op.record(db, event, json!({"device_id":id,"deleted":true}))
        .await
}

pub(super) async fn load_session(
    db: &mut SqliteConnection,
    who: &Principal,
    session: &str,
) -> Result<Value> {
    credentials::uuid(session)?;
    if who.thread.is_some() && who.entry.as_deref() != Some(session) {
        return Err("not_found".into());
    }
    let row = sqlx::query(
        "SELECT e.actor_stage,coalesce(w.generation,1) AS generation FROM entries e
         JOIN assignments a ON a.id=e.actor_stage AND a.status='active'
         JOIN assignments b ON b.id=e.bot_stage AND b.status='active' AND b.kind='self'
         JOIN accounts bot ON bot.id=b.account_id AND bot.platform='acp' AND bot.native='yuki-acp'
         JOIN accounts c ON c.id=a.account_id AND c.platform='acp' AND c.namespace=bot.namespace
         LEFT JOIN main_windows w ON w.conversation=e.id
         WHERE e.id=? AND e.scope='private' AND e.closed_at IS NULL AND e.topic IS NOT NULL
         AND a.original_person=?",
    )
    .bind(session)
    .bind(&who.request_person)
    .fetch_optional(db)
    .await?
    .ok_or("not_found")?;
    Ok(
        json!({"session_id":session,"conversation_id":session,"platform":"acp",
              "binding_id":row.get::<&str,_>("actor_stage"),"generation":row.get::<i64,_>("generation")}),
    )
}

pub(super) async fn new_session(
    db: &mut SqliteConnection,
    who: &Principal,
    request: &str,
) -> Result<Value> {
    if who.thread.is_some() {
        return Err("precondition_failed".into());
    }
    let binding: String = sqlx::query_scalar("SELECT actor_stage FROM entries WHERE id=?")
        .bind(&who.entry)
        .fetch_one(&mut *db)
        .await?;
    let op = Mutation::new(who, request, "client.acp_session_new", &binding, json!({}))?;
    if let Some(result) = op.previous(db).await? {
        load_session(db, who, result["session_id"].as_str().ok_or("not_found")?).await?;
        return Ok(result);
    }
    async fn stage(db: &mut SqliteConnection, person: Option<String>) -> Result<String> {
        let stage = assignment::Action::Open {
            platform: "acp".into(),
            namespace: "personal".into(),
            native: person.clone().unwrap_or_else(|| "yuki-acp".into()),
            person,
            observed: credentials::now()?,
            start: None,
        };
        Ok(assignment::apply(db, &stage).await?["assignment"]
            .as_str()
            .ok_or("not_found")?
            .to_owned())
    }
    let private = entry::Action::Private {
        actor: stage(db, Some(who.request_person.clone())).await?,
        bot: stage(db, None).await?,
        topic: Some(new_id(db).await?),
    };
    let created = entry::apply(db, &private).await?;
    let result = load_session(db, who, created["entry"].as_str().ok_or("not_found")?).await?;
    let event = work::action_event(db, who, request, op.kind).await?;
    op.record(db, event, result).await
}

pub(super) async fn current_move(db: &mut SqliteConnection, id: &str) -> Result<Option<Value>> {
    let row = sqlx::query(
        "SELECT m.* FROM personal_work_moves m WHERE m.work=?
         AND NOT EXISTS(SELECT 1 FROM personal_work_moves n WHERE n.previous=m.id)",
    )
    .bind(id)
    .fetch_optional(db)
    .await?;
    Ok(row.map(|r| {
        json!({"id":r.get::<&str,_>("id"),"work_id":id,
        "conversation_id":r.get::<&str,_>("destination"),"generation":r.get::<i64,_>("generation"),
        "previous_id":r.get::<Option<String>,_>("previous")})
    }))
}

const CONFLICT: &str = "version_conflict";

pub(super) async fn relocate(
    db: &mut SqliteConnection,
    who: &Principal,
    id: &str,
    request: &str,
    target: &str,
    previous: Option<&str>,
) -> Result<Value> {
    credentials::uuid(target)?;
    if let Some(prior) = previous {
        credentials::uuid(prior)?;
    }
    let op = Mutation::new(
        who,
        request,
        "client.work_move",
        id,
        json!({"conversation_id":target,"previous_id":previous}),
    )?;
    crate::work::personal::owner(db, &who.root, id).await?;
    if let Some(result) = op.previous(db).await? {
        return Ok(result);
    }
    let checked = movable(db, &who.root, id, target, previous).await;
    let event = work::action_event(db, who, request, op.kind).await?;
    let generation = match checked {
        // That somebody moved it first is an answer as well: the request keeps it and is never tried anew.
        Err(error) if error.to_string() == CONFLICT => {
            return op
                .record(db, event, json!({"work_id":id,"refused":CONFLICT}))
                .await;
        }
        checked => checked?,
    };
    let moved = shift(db, id, target, generation, previous, event).await?;
    op.record(db, event, moved).await
}

/// The generation of the conversation a Work of this person may be moved to, when nobody has moved it since `previous`.
pub(super) async fn movable(
    db: &mut SqliteConnection,
    root: &str,
    id: &str,
    target: &str,
    previous: Option<&str>,
) -> Result<i64> {
    crate::work::personal::owner(db, root, id).await?;
    // What an error stopped has failed, and a failed Work stays where it is.
    let stopped = crate::runtime::main::watchdog::stopped_work("n.id");
    let generation: i64 = sqlx::query_scalar(&format!(
        "SELECT coalesce(win.generation,1) FROM work_nodes n
         JOIN entries e ON e.id=n.entry AND e.scope='private' AND e.closed_at IS NULL
         JOIN assignments a ON a.id=e.actor_stage AND a.status='active'
         JOIN assignments b ON b.id=e.bot_stage AND b.status='active'
         JOIN persons source ON source.id=a.original_person AND source.enabled
         JOIN main_turns turn ON turn.execution=n.owner_execution
         JOIN main_windows original ON original.conversation=e.id AND original.generation=turn.window
         JOIN entries d ON d.id=?1 AND d.scope='private' AND d.closed_at IS NULL
         JOIN assignments da ON da.id=d.actor_stage AND da.status='active'
         JOIN assignments bot ON bot.id=d.bot_stage AND bot.status='active'
         JOIN persons dest ON dest.id=da.original_person AND dest.enabled
         LEFT JOIN main_windows win ON win.conversation=d.id
         WHERE n.id=?2 AND n.parent IS NULL AND n.root=n.id AND n.status NOT IN ('completed','cancelled','failed') AND NOT {stopped}
         AND coalesce(source.current_root,source.id)=?3 AND coalesce(dest.current_root,dest.id)=?3
         AND EXISTS (SELECT 1 FROM work_accept_sources ws JOIN events ev ON ev.id=ws.event
                     WHERE ws.work=n.id AND ev.entry_id=e.id AND ev.actor_stage=a.id
                     AND json_extract(ev.envelope,'$.kind')='message' AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=ev.id))"))
        .bind(target).bind(id).bind(root).fetch_optional(&mut *db).await?.ok_or("not_found")?;
    let current = current_move(db, id).await?;
    if current.as_ref().and_then(|row| row["id"].as_str()) != previous {
        return Err(CONFLICT.into());
    }
    Ok(generation)
}

/// Moves it. What it was about to send and had not begun to goes to the new place as well (upstream freezes a send's
/// place when it plans it, `social/repository.py`); what it had begun stays where it is.
pub(super) async fn shift(
    db: &mut SqliteConnection,
    id: &str,
    target: &str,
    generation: i64,
    previous: Option<&str>,
    event: i64,
) -> Result<Value> {
    let location = new_id(db).await?;
    sqlx::query("INSERT INTO personal_work_moves VALUES(?,?,?,?,?,?)")
        .bind(&location)
        .bind(id)
        .bind(target)
        .bind(generation)
        .bind(previous)
        .bind(event)
        .execute(&mut *db)
        .await?;
    sqlx::query(
        "INSERT INTO personal_send_moves(execution,operation,location)
         SELECT o.namespace,o.operation_id,?1 FROM work_nodes n JOIN work_runs r ON r.work=n.id JOIN operations o ON o.namespace=r.execution
         WHERE n.root=?2 AND o.action='external' AND o.target='send' AND o.state='intent' AND json_valid(o.payload)
          AND json_extract(o.payload,'$.target') IS NULL AND json_extract(o.payload,'$.reply_to') IS NULL
          AND json_extract(o.payload,'$.reply_to_event_id') IS NULL
          AND NOT EXISTS(SELECT 1 FROM social_plans p WHERE p.namespace=o.namespace AND p.operation_id=o.operation_id)
          AND NOT EXISTS(SELECT 1 FROM social_images i WHERE i.namespace=o.namespace AND i.delivery=o.operation_id)
         ON CONFLICT(execution,operation) DO UPDATE SET location=excluded.location",
    )
    .bind(&location)
    .bind(id)
    .execute(db)
    .await?;
    Ok(
        json!({"id":location,"work_id":id,"conversation_id":target,"generation":generation,"previous_id":previous}),
    )
}
