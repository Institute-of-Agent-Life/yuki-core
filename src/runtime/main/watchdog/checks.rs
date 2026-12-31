//! What the watchdog looks at. Every check reads facts this Host already keeps and asks no model. A problem is
//! present, healthy or undetermined, and only an observed healthy state counts as cleared.
use super::{OWN, Pace, code, iso};
use crate::{Result, store::Store};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::collections::{BTreeMap, BTreeSet, HashMap};

/// How many IDs one issue lists; the count is always exact.
const LISTED_IDS: usize = 20;
const LISTED_HOLDERS: i64 = 5;
const RECLAIM_NOTE: &str = "exclusive_bytes 与 failed_only_bytes 是观察时的可回收估算或上界，受共享引用、GC 宽限期和之后的新引用影响，不保证实际回收量";
/// Why a turn stopped, where that is not an error of the program: a boundary somebody drew, or a source that is gone.
const NO_FAILURE: &str = "'window_reset','source_erased','public_source_changed','send_receipt_source_changed','compact_admin_required','segment_budget','model_request_capacity','media_request_budget_exceeded'";
/// The latest run of a Work and its turn: what an error stopped is held there, and the Work stays open.
const LATEST: &str =
    "JOIN work_runs run ON run.rowid=(SELECT max(rowid) FROM work_runs WHERE work=w.id)
 JOIN executions e ON e.id=run.execution JOIN main_turns t ON t.execution=e.id";
/// Nothing waits for the Work and nobody stopped it, so its held run is where it ended. A refused or lost model
/// request has failed it as well; what else stops a run leaves it open.
const STOPPED: &str =
    "w.status IN('active','queued','failed') AND e.state='held' AND NOT e.cancelled AND t.diagnostic IS NOT NULL
 AND NOT EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=w.id)
 AND NOT EXISTS(SELECT 1 FROM work_waits a WHERE a.work=w.id AND a.state IN('armed','proposed'))";
/// Nothing is told about a source somebody had erased.
const RETAINED: &str =
    "w.goal IS NOT NULL AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source
  OR i.source IN(SELECT event FROM work_sources WHERE work=w.id)
  OR i.source IN(SELECT d.event FROM main_dependencies d WHERE d.execution=x.id
   OR d.execution IN(SELECT execution FROM work_runs WHERE work=w.id)))";
const REQUESTS: &str =
    "(SELECT count(*) FROM model_requests m JOIN activations a ON a.id=m.activation
  JOIN work_runs n ON n.execution=a.execution WHERE n.work=w.id)";
const ORIGIN: &str = "CASE WHEN x.source IS NULL THEN CASE WHEN o.kind='self' THEN 'self_initiative' END
  WHEN EXISTS(SELECT 1 FROM main_quiet_turns q WHERE q.execution=x.id) THEN 'autonomous_group' ELSE 'user_message' END";
const OWNER: &str =
    "CASE o.kind WHEN 'plugin' THEN 'plugin_invocation' WHEN 'schedule' THEN 'automation' END";

#[derive(Default)]
pub(super) struct Observation {
    pub present: BTreeMap<String, Value>,
    /// Keys, or beginnings of keys, that are neither opened nor cleared this time.
    pub undetermined: BTreeSet<String>,
    /// A present key and the person whose own Work it is.
    pub started_by: BTreeMap<String, String>,
    /// The checks that failed, and why.
    pub errors: BTreeMap<&'static str, String>,
}
impl Observation {
    pub fn unknown(&self, key: &str) -> bool {
        self.undetermined
            .iter()
            .any(|prefix| key.starts_with(prefix))
    }
    fn failed(&mut self, check: &'static str, prefixes: &[&str], error: &crate::Error) {
        self.undetermined
            .extend(prefixes.iter().map(|prefix| (*prefix).to_owned()));
        self.present
            .retain(|key, _| !prefixes.iter().any(|prefix| key.starts_with(prefix)));
        self.started_by
            .retain(|key, _| self.present.contains_key(key));
        self.errors.insert(check, code(&error.to_string()).into());
        eprintln!("watchdog check failed: {check}");
    }
}

/// Whether an error of the program stopped the Work this names where it is, a worker included. `id` is read where
/// the statement around this one reads it, also when that names its own Work `w`.
pub(crate) fn stopped_work(id: &str) -> String {
    format!(
        "EXISTS(SELECT 1 FROM (SELECT {id} AS id) named JOIN work_nodes w ON w.id=named.id {LATEST} WHERE {STOPPED} AND t.diagnostic NOT IN({NO_FAILURE}))"
    )
}
pub(crate) async fn stopped(db: &mut SqliteConnection, id: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(&format!("SELECT {}", stopped_work("?")))
        .bind(id)
        .fetch_one(db)
        .await?)
}

/// A Work an error of the program stopped.
pub(super) struct Failed {
    pub id: String,
    pub revision: i64,
    pub entry: String,
    pub goal: String,
    pub updated: i64,
    pub started_by: Option<String>,
    facts: Value,
}

/// Root Works an error stopped, oldest first: every one, or only those named. `started_by` is the person whose
/// own message opened the Work, the only one who can say "continue" to it.
pub(super) async fn failed(
    db: &mut SqliteConnection,
    only: Option<&[String]>,
) -> Result<Vec<Failed>> {
    let only = only.map(serde_json::to_string).transpose()?;
    let rows = sqlx::query(&format!(
        "SELECT w.id,w.entry,w.goal,w.updated,r.revision,
          coalesce(CASE WHEN w.status='failed' THEN (SELECT reason FROM work_admin_metadata WHERE work=w.id) END,t.diagnostic) AS diagnostic,
          {ORIGIN} AS origin,{OWNER} AS owner,{REQUESTS} AS requests,
          (SELECT coalesce(p.current_root,p.id) FROM persons p WHERE p.id=x.original_actor) AS person
         FROM work_nodes w JOIN personal_work_revisions r ON r.work=w.id
         JOIN executions x ON x.id=w.owner_execution LEFT JOIN main_origins o ON o.ref=x.origin {LATEST}
         WHERE w.parent IS NULL AND {STOPPED} AND t.diagnostic NOT IN({NO_FAILURE}) AND {RETAINED}
          AND NOT EXISTS(SELECT 1 FROM work_delegations d WHERE d.work=w.id)
          AND (?1 IS NULL OR w.id IN(SELECT value FROM json_each(?1))) ORDER BY w.updated,w.id"
    ))
    .bind(only)
    .fetch_all(&mut *db)
    .await?;
    let mut found = Vec::new();
    for row in rows {
        let (id, entry): (String, String) = (row.try_get("id")?, row.try_get("entry")?);
        let (revision, updated): (i64, i64) = (row.try_get("revision")?, row.try_get("updated")?);
        let origin: Option<&str> = row.try_get("origin")?;
        let person: Option<String> = row.try_get("person")?;
        let facts = json!({"work_id":id,"revision":revision,"origin":origin,
            "owner":row.try_get::<Option<&str>,_>("owner")?,"conversation_id":entry,"stage":"activation",
            "code":code(row.try_get("diagnostic")?),"failed_at":iso(updated),
            "model_requests":row.try_get::<i64,_>("requests")?});
        found.push(Failed {
            started_by: person.filter(|_| origin == Some("user_message")),
            goal: row.try_get("goal")?,
            id,
            revision,
            entry,
            updated,
            facts,
        });
    }
    Ok(found)
}

async fn works(store: &Store, pace: &Pace, found: &mut Observation) -> Result<()> {
    let mut read = store.readers().begin().await?;
    let db = &mut *read;
    for work in failed(db, None).await? {
        let key = format!("work_failed:{}:{}", work.id, work.revision);
        let mut facts = work.facts;
        facts["resume_blocker"] = json!(crate::work::management::blocked(db, &work.id).await?);
        if let Some(person) = work.started_by {
            found.started_by.insert(key.clone(), person);
        }
        found.present.insert(key, facts);
    }
    let suspended = sqlx::query(&format!(
        "SELECT w.id,w.parent,w.updated,s.reason FROM work_suspensions s JOIN work_nodes w ON w.id=s.work
          JOIN executions x ON x.id=w.owner_execution
          WHERE w.status NOT IN('completed','failed','cancelled') AND {RETAINED}
         UNION ALL SELECT w.id,w.parent,w.updated,t.diagnostic FROM work_nodes w JOIN executions x ON x.id=w.owner_execution {LATEST}
          WHERE {STOPPED} AND t.diagnostic IN('model_request_capacity','media_request_budget_exceeded') AND {RETAINED} ORDER BY 3,1"
    ))
    .fetch_all(&mut *db)
    .await?;
    for row in suspended {
        let id: &str = row.try_get("id")?;
        found.present.insert(
            format!("work_suspended:{id}"),
            json!({"work_id":id,"reason":code(row.try_get("reason")?),"parent_work_id":row.try_get::<Option<&str>,_>("parent")?,
                "suspended_at":iso(row.try_get("updated")?)}),
        );
    }
    storage(db, pace, found).await
}

/// Works that failed: ended so, or held by an error.
fn failures() -> String {
    format!(
        "WITH failure(id) AS(SELECT id FROM work_nodes WHERE status='failed'
          UNION SELECT w.id FROM work_nodes w {LATEST} WHERE {STOPPED} AND t.diagnostic NOT IN({NO_FAILURE})),
         ref(object,owner,failed) AS(SELECT r.object,r.kind||':'||r.owner,r.kind='work' AND r.owner IN(SELECT id FROM failure)
          FROM work_protocol_refs r)"
    )
}
async fn storage(db: &mut SqliteConnection, pace: &Pace, found: &mut Observation) -> Result<()> {
    let used: i64 = sqlx::query_scalar("SELECT coalesce(sum(bytes),0) FROM work_protocol_objects")
        .fetch_one(&mut *db)
        .await?;
    if (used as f64) < pace.cap as f64 * pace.ratio {
        return Ok(());
    }
    // Only a storage issue names the failed Works still holding bytes; giving one up stays the owner's decision
    // in an ordinary turn.
    let failures = failures();
    let rows = sqlx::query(&format!(
        "{failures},held(work,bytes,sole) AS(SELECT substr(f.owner,6),sum(b.bytes),
           sum(CASE WHEN EXISTS(SELECT 1 FROM ref other WHERE other.object=f.object AND other.owner!=f.owner) THEN 0 ELSE b.bytes END)
           FROM ref f JOIN work_protocol_objects b ON b.digest=f.object WHERE f.failed GROUP BY f.owner)
         SELECT h.work,h.bytes,h.sole,count(*) OVER() AS total,w.parent,w.entry,w.updated,v.revision,
          {ORIGIN} AS origin,{OWNER} AS owner,{REQUESTS} AS requests,
          CASE WHEN w.status='failed' THEN coalesce((SELECT reason FROM work_admin_metadata WHERE work=w.id),'failed')
           ELSE t.diagnostic END AS reason
         FROM held h JOIN work_nodes w ON w.id=h.work JOIN personal_work_revisions v ON v.work=w.id
         JOIN executions x ON x.id=w.owner_execution LEFT JOIN main_origins o ON o.ref=x.origin
         LEFT JOIN main_turns t ON t.execution=(SELECT execution FROM work_runs WHERE work=w.id ORDER BY rowid DESC LIMIT 1)
         ORDER BY h.bytes DESC,h.sole DESC,h.work LIMIT ?"
    ))
    .bind(LISTED_HOLDERS)
    .fetch_all(&mut *db)
    .await?;
    let total = rows
        .first()
        .map(|row| row.try_get::<i64, _>("total"))
        .transpose()?
        .unwrap_or(0);
    let reclaimable: i64 = sqlx::query_scalar(&format!(
        "{failures} SELECT coalesce(sum(b.bytes),0) FROM work_protocol_objects b
          WHERE EXISTS(SELECT 1 FROM ref f WHERE f.object=b.digest AND f.failed)
           AND NOT EXISTS(SELECT 1 FROM ref f WHERE f.object=b.digest AND NOT f.failed)"
    ))
    .fetch_one(&mut *db)
    .await?;
    let mut holders = Vec::new();
    for row in &rows {
        holders.push(json!({"work_id":row.try_get::<&str,_>("work")?,"parent_work_id":row.try_get::<Option<&str>,_>("parent")?,
            "revision":row.try_get::<i64,_>("revision")?,"origin":row.try_get::<Option<&str>,_>("origin")?,
            "owner":row.try_get::<Option<&str>,_>("owner")?,"conversation_id":row.try_get::<&str,_>("entry")?,
            "reason":row.try_get::<Option<&str>,_>("reason")?.map(code),"failed_at":iso(row.try_get("updated")?),
            "model_requests":row.try_get::<i64,_>("requests")?,"held_bytes":row.try_get::<i64,_>("bytes")?,
            "exclusive_bytes":row.try_get::<i64,_>("sole")?}));
    }
    // No Work is ever suspended here for its protocol bytes, so none is listed.
    let storage = json!({"usage_bytes":used,"cap_bytes":pace.cap,"suspended_count":0,"suspended_work_ids":[],
        "failed_holders":holders,"failed_holders_total":total,"failed_only_bytes":reclaimable,"reclaim_note":RECLAIM_NOTE});
    // Two levels, two keys: the first stays open at the cap, so reaching it is told again and falling back is not.
    let mut near = storage.clone();
    near["warn_ratio"] = json!(pace.ratio);
    found
        .present
        .insert("protocol_storage_near_cap".into(), near);
    if used >= pace.cap {
        found
            .present
            .insert("protocol_storage_capacity".into(), storage);
    }
    Ok(())
}

async fn delegations(store: &Store, now: i64, pace: &Pace, found: &mut Observation) -> Result<()> {
    let mut read = store.readers().begin().await?;
    let db = &mut *read;
    let cutoff = now - pace.window;
    let records = sqlx::query(
        "SELECT d.work,d.device,d.relationship,d.state,d.reason,w.parent,w.updated,d.created,
          (SELECT max(received) FROM work_delegation_events v WHERE v.work=d.work) AS last_event
         FROM work_delegations d JOIN work_nodes w ON w.id=d.work
         WHERE w.status NOT IN('completed','failed','cancelled') AND w.goal IS NOT NULL
          AND d.state NOT IN('completed','failed','cancelled','released') ORDER BY d.work",
    )
    .fetch_all(&mut *db)
    .await?;
    for record in records {
        let id: &str = record.try_get("work")?;
        let state: &str = record.try_get("state")?;
        // Sent is accepted, refused and settled are over; the rest has no answer yet.
        let controls: Vec<(String, String, String, i64)> = sqlx::query_as(
            "SELECT key,intent,state,created FROM work_native_controls WHERE work=? ORDER BY created,key",
        )
        .bind(id)
        .fetch_all(&mut *db)
        .await?;
        for (key, intent, control, created) in &controls {
            if matches!(control.as_str(), "pending" | "writing" | "unknown") && *created < cutoff {
                found.present.insert(
                    format!("operation_unconfirmed:{key}"),
                    json!({"operation_id":key,"action":intent,"record_id":id,"since":iso(*created)}),
                );
            }
        }
        // An observation tells its own owner.
        if record.try_get::<&str, _>("relationship")? == "observe" {
            continue;
        }
        let parent: Option<&str> = record.try_get("parent")?;
        let reason: Option<&str> = record.try_get("reason")?;
        let base = json!({"record_id":id,"parent_work_id":parent,
            "state":if state == "waiting_parent" {"waiting_user"} else {"waiting_external"},"reason":reason.map(code)});
        if state == "waiting_parent" {
            // Known by the ID stored here: the device's own is free text.
            let requests: Vec<(i64, String, Option<String>, i64)> = sqlx::query_as(&format!(
                "SELECT p.id,r.kind,r.tool,r.received FROM {} JOIN agent_permission_ids p USING(work,turn,permission)
                  WHERE r.work=? AND {} ORDER BY r.received,p.id",
                crate::work::delegation::ASKED,
                crate::work::delegation::UNANSWERED
            ))
            .bind(id)
            .fetch_all(&mut *db)
            .await?;
            if requests.first().is_some_and(|oldest| oldest.3 < cutoff) {
                let mut facts = base;
                facts["requests"] = requests
                    .iter()
                    .take(LISTED_IDS)
                    .map(|(permission, kind, tool, received)| {
                        json!({"permission_id":permission.to_string(),"kind":code(kind),"tool":tool.as_deref().map(code),
                            "received_at":iso(*received)})
                    })
                    .collect();
                facts["request_count"] = json!(requests.len());
                found
                    .present
                    .insert(format!("delegation_waiting_parent:{id}"), facts);
            }
            continue;
        }
        let updated: i64 = record.try_get("updated")?;
        if updated >= cutoff {
            continue;
        }
        let over = |state: &str| matches!(state, "refused" | "settled");
        if !controls.is_empty() && controls.iter().all(|(_, _, state, _)| over(state)) {
            found
                .present
                .insert(format!("delegation_orphaned:{id}"), base);
            continue;
        }
        let last = record
            .try_get::<Option<i64>, _>("last_event")?
            .unwrap_or(updated);
        if last < cutoff {
            let device: &str = record.try_get("device")?;
            let online = crate::host::personal::device_link::linked(db, device).await?;
            let mut facts = base;
            facts["device_id"] = json!(device);
            facts["device_online"] = json!(online);
            facts["last_event_at"] = json!(iso(last));
            let mode = if online { "online" } else { "offline" };
            found
                .present
                .insert(format!("delegation_silent:{id}:{mode}"), facts);
        }
    }
    Ok(())
}

async fn automations(store: &Store, found: &mut Observation) -> Result<()> {
    let rows = sqlx::query(
        "SELECT s.id,s.status,o.id AS run,o.status AS run_status,o.diagnostic,o.planned_utc FROM schedules s
          JOIN schedule_versions v ON v.schedule=s.id AND v.version=s.version AND v.goal IS NOT NULL
          LEFT JOIN schedule_occurrences o ON o.id=(SELECT max(id) FROM schedule_occurrences WHERE schedule=s.id)
          WHERE s.status NOT IN('cancelled','completed')
           AND (s.status IN('failed','blocked') OR coalesce(o.status IN('failed','uncertain','blocked'),0)) ORDER BY s.id",
    )
    .fetch_all(store.readers())
    .await?;
    for row in rows {
        let id: i64 = row.try_get("id")?;
        let planned = row
            .try_get::<Option<i64>, _>("planned_utc")?
            .and_then(chrono::DateTime::from_timestamp_millis);
        found.present.insert(
            format!("automation:{id}"),
            json!({"automation_id":id,"status":row.try_get::<&str,_>("status")?,"run_id":row.try_get::<Option<i64>,_>("run")?,
                "run_status":row.try_get::<Option<&str>,_>("run_status")?,
                "error_category":row.try_get::<Option<&str>,_>("diagnostic")?.map(code),
                "scheduled_for":planned.map(|at| at.to_rfc3339())}),
        );
    }
    Ok(())
}

/// Since when each state that is not told at once has been seen. A restart starts it over.
#[derive(Default)]
pub(super) struct Seen(HashMap<String, i64>);
impl Seen {
    /// Every other state under the prefix restarts its clock.
    fn only(&mut self, prefix: &str, key: Option<&str>) {
        self.0
            .retain(|seen, _| !seen.starts_with(prefix) || Some(seen.as_str()) == key);
    }
    fn since(&mut self, key: &str, now: i64) -> i64 {
        *self.0.entry(key.to_owned()).or_insert(now)
    }
}

/// One loop this Host keeps: whether it runs, and the category of its last error by the name of its field.
type Loop = (&'static str, bool, Option<(&'static str, Option<String>)>);
fn kept(store: &Store) -> Vec<Loop> {
    let Some(service) = store.control.as_ref() else {
        return Vec::new();
    };
    let mut kept = Vec::new();
    let (work, running) = service.worker_state("work");
    let runtime = store.active_turns.runtime_status(work, running);
    let error = |name: &str| runtime[name].as_str().map(str::to_owned);
    for (name, worker, field) in [
        (
            "runtime_work",
            "work",
            Some(("maintenance", error("maintenance_error_category"))),
        ),
        (
            "runtime_work_waits",
            "work",
            Some(("wait", error("wait_error_category"))),
        ),
        ("maintenance", "history", None),
        ("media", "media", None),
        ("memory_delivery", "memory_delivery", None),
        ("chat_commands", "chat_commands", None),
        ("subagents", "subagents", None),
        ("automation_worker", "automation", None),
    ] {
        // One not registered yet, or turned off, is no stopped loop.
        let (enabled, running) = service.worker_state(worker);
        if enabled {
            kept.push((name, running, field));
        }
    }
    kept
}
pub(super) fn loops(
    facts: Vec<Loop>,
    now: i64,
    pace: &Pace,
    seen: &mut Seen,
    found: &mut Observation,
) {
    for (name, running, error) in facts {
        if !running {
            found
                .present
                .insert(format!("loop_stopped:{name}"), json!({"loop":name}));
        }
        let Some((field, category)) = error else {
            continue;
        };
        let prefix = format!("loop_error:{name}:{field}:");
        let category = category.as_deref().map(code);
        let key = category.map(|category| format!("{prefix}{category}"));
        seen.only(&prefix, key.as_deref());
        let Some(key) = key else {
            continue;
        };
        let since = seen.since(&key, now);
        if now - since >= pace.window {
            found.present.insert(
                key,
                json!({"loop":name,"field":field,"category":category,"since":iso(since)}),
            );
        } else {
            found.undetermined.insert(key);
        }
    }
}

pub(super) struct Component {
    /// None: it cannot be told this time.
    pub healthy: Option<bool>,
    pub state: String,
    /// Whether the state itself is stored, so that it is told at once.
    pub durable: bool,
}
async fn parts(store: &Store, hub: &crate::gateway::qq::Hub) -> Result<Vec<(String, Component)>> {
    let mut parts = Vec::new();
    if let Some(healthy) = hub.healthy() {
        let state = "unhealthy".into();
        parts.push((
            "gateway:qq".to_owned(),
            Component {
                healthy: Some(healthy),
                state,
                durable: false,
            },
        ));
    }
    if crate::host::maintenance_state(store).await?["dream"]["enabled"] == true {
        let last: Option<String> = sqlx::query_scalar(
            "SELECT status FROM (SELECT status,coalesce(completed_at,started_at) AS stamp,rowid AS number FROM memory_dream_runs
              UNION ALL SELECT status,finished_at,rowid FROM maintenance_dream_runs)
             WHERE status!='running' ORDER BY julianday(stamp) DESC,number DESC LIMIT 1",
        )
        .fetch_optional(store.readers())
        .await?;
        parts.push((
            "memory_dream".to_owned(),
            Component {
                healthy: Some(last.as_deref() != Some("failed")),
                state: "failed".into(),
                durable: true,
            },
        ));
    }
    if let Some(failed) = crate::memory::embedding::failed(store).await? {
        parts.push((
            "memory_embeddings".to_owned(),
            Component {
                healthy: Some(!failed),
                state: "failed_jobs".into(),
                durable: true,
            },
        ));
    }
    let fallbacks = crate::model::profile_store::fallbacks(store).await?;
    for (name, fact) in fallbacks.as_object().into_iter().flatten() {
        parts.push((
            name.clone(),
            Component {
                healthy: fact["healthy"].as_bool(),
                state: fact["state"].as_str().unwrap_or("unknown").into(),
                durable: fact["durable"] == true,
            },
        ));
    }
    Ok(parts)
}
pub(super) fn components(
    facts: Vec<(String, Component)>,
    now: i64,
    pace: &Pace,
    seen: &mut Seen,
    found: &mut Observation,
) {
    for (name, fact) in facts {
        let prefix = format!("component:{name}:");
        match fact.healthy {
            None => {
                found.undetermined.insert(prefix);
            }
            Some(true) => seen.only(&prefix, None),
            Some(false) => {
                let state = code(&fact.state);
                let key = format!("{prefix}{state}");
                seen.only(&prefix, Some(&key));
                let since = seen.since(&key, now);
                if fact.durable || now - since >= pace.window {
                    found.present.insert(
                        key,
                        json!({"component":name,"state":state,"since":iso(since)}),
                    );
                } else {
                    found.undetermined.insert(key);
                }
            }
        }
    }
}

/// Every check once. One that fails leaves what it looks at undetermined, and the others go on.
pub(super) async fn observe(
    store: &Store,
    hub: &crate::gateway::qq::Hub,
    now: i64,
    pace: &Pace,
    seen: &mut Seen,
) -> Observation {
    let mut found = Observation::default();
    let done = works(store, pace, &mut found).await;
    if let Err(error) = done {
        let own = format!("{OWN}work_failed:");
        let prefixes = [
            "work_suspended:",
            "work_failed:",
            own.as_str(),
            "protocol_storage_",
        ];
        found.failed("works", &prefixes, &error);
    }
    let done = delegations(store, now, pace, &mut found).await;
    if let Err(error) = done {
        let prefixes = ["delegation_", "operation_unconfirmed:"];
        found.failed("delegations", &prefixes, &error);
    }
    let done = automations(store, &mut found).await;
    if let Err(error) = done {
        found.failed("automations", &["automation:"], &error);
    }
    loops(kept(store), now, pace, seen, &mut found);
    match parts(store, hub).await {
        Ok(facts) => components(facts, now, pace, seen, &mut found),
        Err(error) => found.failed("components", &["component:"], &error),
    }
    found
}
