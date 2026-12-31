//! The watchdog finds what is stuck, registers each occurrence once for each person, and lets Yuki tell it.
//!
//! Superusers are told every problem. The person whose own message opened a Work is told that an error stopped it,
//! and nothing else. An issue is the same one while its key is: it opens when a check first sees it, is told when
//! one private turn delivered it, and is over once it was seen healthy for the no-progress window. That clock is
//! kept in memory, so a restart only delays the end. A turn goes through the private route the person set, runs
//! as SELF, and only reports; its row is the receipt. One that failed is tried once more; one whose delivery is
//! unknown never is. Nothing here holds real work back.
mod checks;
use super::{Action, Change, Config, domain};
use crate::{
    Result,
    identity::new_id,
    social::{
        content::{Canonical, Stored, stored_target},
        send::Route,
    },
    store::Store,
};
pub(crate) use checks::{stopped, stopped_work};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::sync::{Notify, watch};

const WATCHDOG: &str = "watchdog";
/// Tells a person about their own stopped tasks; the other kind reports to superusers.
const OWN_TASKS: &str = "own_tasks";
/// The same failure, told to the person who started the Work, is their own row.
const OWN: &str = "own_";
/// A failed attempt is tried once more; after a second the issues wait for the next batch.
const ATTEMPTS: i64 = 2;
/// How much of a task's own words is quoted.
const TASK_CHARACTERS: usize = 160;
/// How often the loop looks whether a turn ended, or a check is due.
const POLL: Duration = Duration::from_millis(250);

const CONTENT: &str = "看门狗发现了上面运行资料 watchdog 里的新问题。用 send 告诉对方发生了什么、影响什么、建议怎么处理，用你自己的话说，并写出处理需要的内部 ID；这次只汇报，不执行任何管理操作，对方同意后会在普通对话里处理。";
const OWN_CONTENT: &str = "对方交给你的事里，上面运行资料 stopped_tasks 列出的几件因为程序出错停下了，还没做完。用 send 告诉对方是哪件事停了，用你自己的话说。can_continue 是 true 的，告诉对方想接着做，就在 where 写的那个聊天里说“继续”；是 false 的，说明原来的接不上了，还需要就重新说一次。只说这些：不讲内部编号和错误细节，不给排查或管理建议，这次也不替对方接着做。";
const REPLY_HINT: &str = "上面是聊天记录，显示的是已送达的消息，不要模仿记录续写。你写在最终正文里的话，对方一个字都看不到。想发言就直接调用 send 工具，把原话放进 text，想安静就不调用。";

pub(super) async fn configure(
    db: &mut SqliteConnection,
    person: &str,
    entry: Option<&str>,
) -> Result<Value> {
    let Some(entry) = entry else {
        sqlx::query("UPDATE proactive_routes SET enabled=0 WHERE person=?")
            .bind(person)
            .execute(db)
            .await?;
        return Ok(json!({"person":person,"enabled":false}));
    };
    let available: bool = sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM proactive_places WHERE person=? AND entry=?)",
    )
    .bind(person)
    .bind(entry)
    .fetch_one(&mut *db)
    .await?;
    if !available {
        return Err("active private receiver required".into());
    }
    let revision = new_id(db).await?;
    sqlx::query(
        "INSERT INTO proactive_routes(person,entry,revision,enabled) VALUES(?,?,?,1)
        ON CONFLICT(person) DO UPDATE SET entry=excluded.entry,revision=excluded.revision,enabled=1
        WHERE entry<>excluded.entry OR enabled=0",
    )
    .bind(person)
    .bind(entry)
    .bind(revision)
    .execute(db)
    .await?;
    Ok(json!({"person":person,"entry":entry,"enabled":true}))
}

/// Two people become one, and so do the places they are written to of Yuki's own accord. The person who stays keeps
/// a place they paused or can still be reached at; otherwise they get the other one's, if that is open and works.
pub(crate) async fn merge(db: &mut SqliteConnection, source: &str, target: &str) -> Result<()> {
    // Whose a route is, where it leads, whether it is on, and whether either of them is reached there now.
    type Kept = (String, String, bool, bool);
    let routes: Vec<Kept> = sqlx::query_as(
        "SELECT r.person,r.entry,r.enabled,EXISTS(SELECT 1 FROM entries e
           JOIN assignments a ON a.id=e.actor_stage AND a.kind='person' AND a.status='active'
           JOIN assignments b ON b.id=e.bot_stage AND b.kind='self' AND b.status='active'
           JOIN persons p ON p.id=a.original_person AND p.enabled
           JOIN persons root ON root.id=coalesce(p.current_root,p.id) AND root.enabled AND root.id IN(?1,?2)
           WHERE e.id=r.entry AND e.scope='private' AND e.closed_at IS NULL)
         FROM proactive_routes r WHERE r.person IN(?1,?2)",
    )
    .bind(source)
    .bind(target)
    .fetch_all(&mut *db)
    .await?;
    let of = |person: &str| routes.iter().find(|route| route.0 == person);
    let kept = of(target).is_some_and(|route| !route.2 || route.3);
    let open: bool = sqlx::query_scalar("SELECT enabled FROM persons WHERE id=?")
        .bind(target)
        .fetch_one(&mut *db)
        .await?;
    let inherited = of(source).filter(|route| !kept && open && route.2 && route.3);
    if let Some(route) = inherited {
        let revision = new_id(db).await?;
        sqlx::query(
            "INSERT INTO proactive_routes(person,entry,revision,enabled) VALUES(?,?,?,1)
             ON CONFLICT(person) DO UPDATE SET entry=excluded.entry,revision=excluded.revision,enabled=1",
        )
        .bind(target)
        .bind(&route.1)
        .bind(revision)
        .execute(&mut *db)
        .await?;
    }
    let lapsed = !kept && inherited.is_none();
    sqlx::query("DELETE FROM proactive_routes WHERE person=?1 OR (?3 AND person=?2)")
        .bind(source)
        .bind(target)
        .bind(lapsed)
        .execute(db)
        .await?;
    Ok(())
}

/// A reason or category as facts carry it; free text never passes.
fn code(value: &str) -> &str {
    let plain = |b: u8| b.is_ascii_alphanumeric() || b"_.:-".contains(&b);
    if (1..=64).contains(&value.len()) && value.bytes().all(plain) {
        value
    } else {
        "other"
    }
}
/// An instant as every other runtime material shows it, in UTC+8.
fn iso(at: i64) -> Option<String> {
    let zone = chrono::FixedOffset::east_opt(8 * 3600)?;
    Some(
        chrono::DateTime::from_timestamp_millis(at)?
            .with_timezone(&zone)
            .to_rfc3339(),
    )
}

/// The settings one check runs under.
#[derive(Clone, Copy)]
struct Pace {
    interval: Duration,
    window: i64,
    pause: i64,
    ratio: f64,
    cap: i64,
}
impl Pace {
    fn now() -> Self {
        let work = &crate::settings::get().work;
        Self {
            interval: work.watchdog_interval,
            window: work.watchdog_no_progress,
            pause: work.watchdog_pause,
            ratio: work.storage_warn_ratio,
            cap: work.protocol_bytes,
        }
    }
}

/// What the loop knows of itself, for health; no IDs.
#[derive(Clone, Default, serde::Serialize)]
struct Status {
    enabled: Option<bool>,
    running: bool,
    last_check_at: Option<String>,
    last_error_category: Option<String>,
    check_errors: BTreeMap<&'static str, String>,
    open_issues: usize,
    attempts_running: usize,
    last_attempt_error_category: Option<String>,
}
/// Shared between the loop, health and what asks for a check at once.
#[derive(Clone)]
pub(crate) struct Signal {
    status: watch::Sender<Status>,
    check: Arc<Notify>,
}
impl Default for Signal {
    fn default() -> Self {
        Self {
            status: watch::channel(Status::default()).0,
            check: Arc::default(),
        }
    }
}
impl Signal {
    pub(crate) fn status(&self) -> Value {
        json!(*self.status.borrow())
    }
    /// Look now, not only at the next interval.
    pub(crate) fn check(&self) {
        self.check.notify_one();
    }
}

type Key = (String, String);
/// A registered issue, and the state of the turn that tells it.
struct Registered {
    turn: Option<String>,
    spent: bool,
}
/// The turn that tells some issues to one person: an open one that still takes them, or a new one.
struct Batch {
    person: String,
    kind: &'static str,
    turn: Option<String>,
    keys: Vec<String>,
}
#[derive(Default)]
pub struct Plan {
    inserts: Vec<(String, String, Value)>,
    deletes: Vec<Key>,
    batches: Vec<Batch>,
}
impl Plan {
    fn is_empty(&self) -> bool {
        self.inserts.is_empty() && self.deletes.is_empty() && self.batches.is_empty()
    }
}

/// What the store holds when a plan is made.
#[derive(Default)]
struct Known {
    /// Everybody a check may concern, and whether they are a superuser.
    people: BTreeMap<String, bool>,
    issues: BTreeMap<Key, Registered>,
    /// The turn of a person and kind that is not over, and whether it waits to start.
    open: HashMap<(String, String), (String, bool)>,
}

/// Pure: what the observation changes. `absent` is since when each registered issue was seen healthy.
fn plan(
    now: i64,
    window: i64,
    seen: &checks::Observation,
    known: &Known,
    absent: &mut HashMap<Key, i64>,
) -> Plan {
    let mut plan = Plan::default();
    let mut audience: BTreeMap<(&str, &'static str), BTreeMap<String, Value>> = known
        .people
        .iter()
        .filter(|(_, superuser)| **superuser)
        .map(|(person, _)| ((person.as_str(), WATCHDOG), seen.present.clone()))
        .collect();
    let registered: HashSet<&str> = known.issues.keys().map(|(_, key)| key.as_str()).collect();
    for (key, person) in &seen.started_by {
        let own = format!("{OWN}{key}");
        // A superuser already hears it with everything else, and a failure registered before, by an earlier
        // version too, is no news.
        if known.people.get(person) == Some(&false)
            && (!registered.contains(key.as_str())
                || known.issues.contains_key(&(person.clone(), own.clone())))
        {
            let facts = &seen.present[key];
            let facts = json!({"work_id":facts["work_id"],"revision":facts["revision"]});
            audience
                .entry((person.as_str(), OWN_TASKS))
                .or_default()
                .insert(own, facts);
        }
    }
    absent.retain(|key, _| known.issues.contains_key(key));
    for issue in known.issues.keys() {
        let (person, key) = issue;
        let kind = if key.starts_with(OWN) {
            OWN_TASKS
        } else {
            WATCHDOG
        };
        if kind == WATCHDOG && known.people.get(person) != Some(&true) {
            plan.deletes.push(issue.clone());
        } else if audience
            .get(&(person.as_str(), kind))
            .is_some_and(|present| present.contains_key(key))
        {
            absent.remove(issue);
        } else if !seen.unknown(key) && now - *absent.entry(issue.clone()).or_insert(now) >= window
        {
            absent.remove(issue);
            plan.deletes.push(issue.clone());
        }
    }
    for ((person, kind), present) in audience {
        let mut keys = Vec::new();
        let mut fresh = false;
        for (key, facts) in present {
            match known.issues.get(&(person.to_owned(), key.clone())) {
                None => {
                    plan.inserts.push((person.to_owned(), key.clone(), facts));
                    fresh = true;
                }
                Some(issue) if issue.turn.is_none() => fresh = true,
                // Told nothing after its retry: it joins the next new batch.
                Some(issue) if issue.spent => {}
                Some(_) => continue,
            }
            keys.push(key);
        }
        let turn = known.open.get(&(person.to_owned(), kind.to_owned()));
        // One that runs, or awaits its retry, takes nothing more: the next batch does.
        if !fresh || turn.is_some_and(|(_, pending)| !pending) {
            continue;
        }
        plan.batches.push(Batch {
            person: person.to_owned(),
            kind,
            turn: turn.map(|(id, _)| id.clone()),
            keys,
        });
    }
    plan
}

/// One write of the watchdog.
pub enum Step {
    Register(Plan, i64),
    Attempt(Attempt),
    /// The run of this turn is over: settle it from what was delivered.
    Settle(String, i64),
    /// The process that ran the turns begun before the first time is gone, and so are they; now is the second.
    Lost(i64, i64),
}
pub struct Attempt {
    turn: String,
    now: i64,
    /// Issues seen healthy by now: a turn does not tell them.
    gone: HashSet<Key>,
    /// The place of the person's route and its revision, when it was reachable a moment ago.
    online: Option<(String, String, String)>,
}

pub(super) async fn apply(db: &mut SqliteConnection, cfg: &Config, step: &Step) -> Result<Value> {
    match step {
        Step::Register(plan, now) => register(db, plan, *now).await?,
        Step::Attempt(attempt) => return Ok(json!(attempt.start(db, cfg).await?)),
        Step::Settle(turn, now) => settle(db, turn, *now, false).await?,
        Step::Lost(since, now) => lost(db, *since, *now).await?,
    }
    Ok(Value::Null)
}

async fn register(db: &mut SqliteConnection, plan: &Plan, now: i64) -> Result<()> {
    for (person, key, facts) in &plan.inserts {
        // Read again: somebody forgotten since is told nothing.
        sqlx::query(
            "INSERT INTO watchdog_issues(person,issue_key,opened,facts)
              SELECT id,?2,?3,?4 FROM persons WHERE id=?1 AND enabled ON CONFLICT(person,issue_key) DO NOTHING",
        )
        .bind(person)
        .bind(key)
        .bind(now)
        .bind(facts.to_string())
        .execute(&mut *db)
        .await?;
    }
    for (person, key) in &plan.deletes {
        sqlx::query("DELETE FROM watchdog_issues WHERE person=? AND issue_key=?")
            .bind(person)
            .bind(key)
            .execute(&mut *db)
            .await?;
    }
    for batch in &plan.batches {
        let turn = match &batch.turn {
            Some(turn) => turn.clone(),
            None => {
                let turn = new_id(db).await?;
                sqlx::query(
                    "INSERT INTO proactive_turns(id,kind,person,state,created,updated)
                      SELECT ?1,?2,id,'pending',?4,?4 FROM persons WHERE id=?3 AND enabled",
                )
                .bind(&turn)
                .bind(batch.kind)
                .bind(&batch.person)
                .bind(now)
                .execute(&mut *db)
                .await?;
                turn
            }
        };
        // Only a turn that has not started takes new rows; the others wait for the next batch.
        sqlx::query(
            "UPDATE watchdog_issues SET turn=?1 WHERE person=?2 AND issue_key IN(SELECT value FROM json_each(?3))
              AND EXISTS(SELECT 1 FROM proactive_turns WHERE id=?1 AND state='pending')",
        )
        .bind(&turn)
        .bind(&batch.person)
        .bind(serde_json::to_string(&batch.keys)?)
        .execute(&mut *db)
        .await?;
    }
    Ok(())
}

impl Attempt {
    /// One attempt of one turn; what became of it.
    async fn start(&self, db: &mut SqliteConnection, cfg: &Config) -> Result<&'static str> {
        let row = sqlx::query(
            "SELECT t.kind,t.attempts,p.id AS person,p.enabled,p.admin FROM proactive_turns t
              JOIN persons raw ON raw.id=t.person JOIN persons p ON p.id=coalesce(raw.current_root,raw.id)
              WHERE t.id=? AND t.state IN('pending','failed')",
        )
        .bind(&self.turn)
        .fetch_optional(&mut *db)
        .await?;
        let Some(row) = row else {
            return Ok("not_due");
        };
        let own = row.try_get::<&str, _>("kind")? == OWN_TASKS;
        let enabled: bool = row.try_get("enabled")?;
        if !enabled || !own && !row.try_get::<bool, _>("admin")? {
            let reason = if own {
                "recipient_disabled"
            } else {
                "recipient_not_superuser"
            };
            self.close(db, reason).await?;
            return Ok(reason);
        }
        let person: String = row.try_get("person")?;
        let (entry, revision) = match self.route(db, &person).await? {
            Ok(route) => route,
            Err(reason) => return self.note(db, reason).await,
        };
        let busy: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM main_turns t JOIN executions x ON x.id=t.execution JOIN main_work_lanes l ON l.execution=x.id
              WHERE t.conversation=?1 AND l.lane='entry:'||?1 AND x.state IN('pending','running') AND NOT x.cancelled
               AND NOT EXISTS(SELECT 1 FROM work_suspensions s WHERE s.work=x.work_id))",
        )
        .bind(&entry)
        .fetch_one(&mut *db)
        .await?;
        if busy {
            return self.note(db, "conversation_busy").await;
        }
        let material = if own {
            self.own_material(db, &person, &entry).await?
        } else {
            self.material(db).await?
        };
        let Some((mut material, sources)) = material else {
            // Everything cleared before Yuki could say it: she says nothing.
            self.close(db, "cleared_before_start").await?;
            return Ok("cleared_before_start");
        };
        material["origin"] = json!("proactive_private");
        material["proactive_turn_id"] = json!(self.turn);
        material["reply_hint"] = json!(REPLY_HINT);
        let attempt = row.try_get::<i64, _>("attempts")? + 1;
        let origin = format!("proactive:{}:{attempt}", self.turn);
        sqlx::query("INSERT INTO main_origins(ref,kind,conversation) VALUES(?,'self',?)")
            .bind(&origin)
            .bind(&entry)
            .execute(&mut *db)
            .await?;
        // Running before its execution is made: the route of that execution is read from this row.
        sqlx::query(
            "UPDATE proactive_turns SET state='running',reason=NULL,result=NULL,execution=NULL,entry=?2,route_revision=?3,
              origin=?4,attempts=?5,started=?6,updated=?6 WHERE id=?1",
        )
        .bind(&self.turn)
        .bind(&entry)
        .bind(&revision)
        .bind(&origin)
        .bind(attempt)
        .bind(self.now)
        .execute(&mut *db)
        .await?;
        let content = if own { OWN_CONTENT } else { CONTENT };
        let trigger = Action::Trigger {
            id: origin,
            key: "report".into(),
            body: json!({"text":content,"context":[material]}).to_string(),
        };
        let made = domain::operator(db, cfg, &trigger).await?;
        let execution = made["execution"].as_str().ok_or("missing execution")?;
        sqlx::query("UPDATE proactive_turns SET execution=? WHERE id=?")
            .bind(execution)
            .bind(&self.turn)
            .execute(&mut *db)
            .await?;
        // What it quotes of somebody's messages is erased with them, and then not told.
        for event in sources {
            sqlx::query("INSERT OR IGNORE INTO main_dependencies(execution,event) VALUES(?,?)")
                .bind(execution)
                .bind(event)
                .execute(&mut *db)
                .await?;
        }
        Ok("started")
    }

    /// Only the route as the person set it; no other account or Bot stands in for it.
    async fn route(
        &self,
        db: &mut SqliteConnection,
        person: &str,
    ) -> Result<std::result::Result<(String, String), &'static str>> {
        let row = sqlx::query(
            "SELECT r.entry,r.revision,r.enabled,e.closed_at,b.status,d.stage
              FROM proactive_routes r JOIN entries e ON e.id=r.entry LEFT JOIN assignments b ON b.id=e.bot_stage
              LEFT JOIN proactive_places d ON d.person=r.person AND d.entry=r.entry WHERE r.person=?",
        )
        .bind(person)
        .fetch_optional(db)
        .await?;
        let Some(row) = row else {
            return Ok(Err("route_none"));
        };
        let (entry, revision): (String, String) = (row.try_get("entry")?, row.try_get("revision")?);
        let stage: Option<String> = row.try_get("stage")?;
        Ok(if !row.try_get::<bool, _>("enabled")? {
            Err("route_paused")
        } else if row.try_get::<Option<&str>, _>("status")? != Some("active") {
            Err("route_presence_unavailable")
        } else if row.try_get::<Option<i64>, _>("closed_at")?.is_some() {
            Err("conversation_missing")
        } else if let Some(stage) = stage {
            // What was found reachable is this place as it is set now, not the one before it.
            let here = (entry, stage, revision);
            if self.online.as_ref() == Some(&here) {
                Ok((here.0, here.2))
            } else {
                Err("route_original_presence_unavailable")
            }
        } else {
            Err("route_binding_unavailable")
        })
    }

    /// Why it could not start; it stays as it is and is looked at again.
    async fn note(&self, db: &mut SqliteConnection, reason: &'static str) -> Result<&'static str> {
        sqlx::query(
            "UPDATE proactive_turns SET reason=?2,updated=?3 WHERE id=?1 AND reason IS NOT ?2",
        )
        .bind(&self.turn)
        .bind(reason)
        .bind(self.now)
        .execute(db)
        .await?;
        Ok(reason)
    }
    async fn close(&self, db: &mut SqliteConnection, reason: &str) -> Result<()> {
        sqlx::query("UPDATE proactive_turns SET state='finished',reason=?,updated=? WHERE id=?")
            .bind(reason)
            .bind(self.now)
            .bind(&self.turn)
            .execute(db)
            .await?;
        Ok(())
    }

    /// The issues still worth saying; the others of this turn are not told by it.
    async fn material(&self, db: &mut SqliteConnection) -> Result<Option<Material>> {
        let rows = sqlx::query(
            "SELECT person,issue_key,opened,facts FROM watchdog_issues WHERE turn=? ORDER BY issue_key",
        )
        .bind(&self.turn)
        .fetch_all(&mut *db)
        .await?;
        let (mut said, mut issues) = (Vec::new(), Vec::new());
        for row in rows {
            let issue: Key = (row.try_get("person")?, row.try_get("issue_key")?);
            // Only a problem seen healthy is left out; one that could not be looked at is said.
            if self.gone.contains(&issue) {
                continue;
            }
            let facts: Value = serde_json::from_str(row.try_get("facts")?)?;
            issues
                .push(json!({"key":issue.1,"opened_at":iso(row.try_get("opened")?),"facts":facts}));
            said.push(issue.1);
        }
        sqlx::query(
            "UPDATE watchdog_issues SET turn=NULL WHERE turn=? AND issue_key NOT IN(SELECT value FROM json_each(?))",
        )
        .bind(&self.turn)
        .bind(serde_json::to_string(&said)?)
        .execute(db)
        .await?;
        let total = issues.len();
        Ok((total > 0).then(|| {
            let material = json!({"watchdog":{"issues":issues,"issues_total":total}});
            (material, Vec::new())
        }))
    }

    /// What stopped, in the person's own words; a Work that went on is left out.
    async fn own_material(
        &self,
        db: &mut SqliteConnection,
        person: &str,
        here: &str,
    ) -> Result<Option<Material>> {
        let told: Vec<(String, i64)> = sqlx::query_as(
            "SELECT json_extract(facts,'$.work_id'),json_extract(facts,'$.revision') FROM watchdog_issues
              WHERE turn=? AND json_extract(facts,'$.work_id') IS NOT NULL",
        )
        .bind(&self.turn)
        .fetch_all(&mut *db)
        .await?;
        let names: Vec<String> = told.iter().map(|(work, _)| work.clone()).collect();
        let (mut tasks, mut sources) = (Vec::new(), Vec::new());
        for work in checks::failed(db, Some(&names)).await? {
            // Whose task it is, is asked again: nobody is told of another person's.
            if work.started_by.as_deref() != Some(person)
                || !told
                    .iter()
                    .any(|(id, revision)| *id == work.id && *revision == work.revision)
            {
                continue;
            }
            // A Work the Host opened for a message has no goal of its own: the message says what it was.
            let request = crate::work::unnamed::request(db, &work.id).await?;
            let task = request.unwrap_or(work.goal);
            let task: String = task.chars().take(TASK_CHARACTERS).collect();
            let group: bool = sqlx::query_scalar("SELECT scope='group' FROM entries WHERE id=?")
                .bind(&work.entry)
                .fetch_one(&mut *db)
                .await?;
            let place = if work.entry == here {
                "这个私聊"
            } else if group {
                "原来的群聊"
            } else {
                "原来的私聊"
            };
            let blocked = crate::work::management::blocked(db, &work.id).await?;
            tasks.push(
                json!({"task":task,"stopped_at":iso(work.updated),"where":place,
                "can_continue":blocked.is_none()}),
            );
            let events: Vec<i64> = sqlx::query_scalar(
                "SELECT event FROM work_sources WHERE work=?1 UNION SELECT x.source FROM work_nodes w
                  JOIN executions x ON x.id=w.owner_execution WHERE w.id=?1 AND x.source IS NOT NULL",
            )
            .bind(&work.id)
            .fetch_all(&mut *db)
            .await?;
            sources.extend(events);
        }
        Ok((!tasks.is_empty()).then(|| (json!({"stopped_tasks":tasks}), sources)))
    }
}
/// What a turn is told, and the messages it quotes.
type Material = (Value, Vec<i64>);

/// What became of a part, or of a send, in the words of a delivery receipt.
fn delivery(state: &str) -> &'static str {
    match state {
        "confirmed" => "succeeded",
        "failed" => "failed",
        "prepared" | "intent" => "not_sent",
        _ => "unknown",
    }
}
/// Before anything runs: a notice an earlier process left under way does not go on. What it had delivered counts.
async fn lost(db: &mut SqliteConnection, since: i64, now: i64) -> Result<()> {
    let turns: Vec<String> =
        sqlx::query_scalar("SELECT id FROM proactive_turns WHERE state='running' AND coalesce(started,0)<? ORDER BY id")
            .bind(since)
            .fetch_all(&mut *db)
            .await?;
    for turn in turns {
        sqlx::query(
            "UPDATE executions SET cancelled=1,state='held' WHERE state IN('pending','running')
              AND id=(SELECT execution FROM proactive_turns WHERE id=?)",
        )
        .bind(&turn)
        .execute(&mut *db)
        .await?;
        settle(db, &turn, now, true).await?;
    }
    Ok(())
}
/// One complete send stands, however the turn ended; a partial or unknown delivery is never sent again.
async fn settle(db: &mut SqliteConnection, turn: &str, now: i64, lost: bool) -> Result<()> {
    let row = sqlx::query(
        "SELECT p.execution,x.cancelled,t.diagnostic FROM proactive_turns p LEFT JOIN executions x ON x.id=p.execution
          LEFT JOIN main_turns t ON t.execution=x.id WHERE p.id=? AND p.state='running'",
    )
    .bind(turn)
    .fetch_optional(&mut *db)
    .await?;
    let Some(row) = row else {
        return Ok(());
    };
    let execution: Option<String> = row.try_get("execution")?;
    // A send that did not go out through QQ has no parts here, only what became of it. A picture asked for alone
    // is chosen and sent later: it told nobody anything.
    let sends: Vec<(String, String)> = sqlx::query_as(
        "SELECT o.operation_id,o.state FROM operations o WHERE o.namespace=? AND o.target='send' AND o.parent IS NULL
          AND (EXISTS(SELECT 1 FROM social_parts p WHERE p.namespace=o.namespace AND p.operation_id=o.operation_id)
           OR (o.state IN('dispatched','confirmed','unknown') AND (CASE WHEN json_valid(o.payload) THEN coalesce(json_extract(o.payload,'$.text'),'')<>'' END
             OR NOT EXISTS(SELECT 1 FROM social_images i WHERE i.namespace=o.namespace AND i.operation_id=o.operation_id)))) ORDER BY o.rowid",
    )
    .bind(&execution)
    .fetch_all(&mut *db)
    .await?;
    let mut deliveries = Vec::new();
    let mut statuses = HashSet::new();
    let mut messages = 0;
    for (id, state) in sends {
        let parts: Vec<String> = sqlx::query_scalar(
            "SELECT state FROM social_parts WHERE namespace=? AND operation_id=? ORDER BY ordinal",
        )
        .bind(&execution)
        .bind(&id)
        .fetch_all(&mut *db)
        .await?;
        let whole = [state.clone()];
        let parts = if parts.is_empty() {
            &whole[..]
        } else {
            &parts[..]
        };
        let parts: Vec<&str> = parts.iter().map(|part| delivery(part)).collect();
        let sent = parts.iter().filter(|part| **part == "succeeded").count();
        messages += sent;
        let status = if state == "confirmed" {
            "succeeded"
        } else if sent > 0 && sent == parts.len() {
            "unknown"
        } else if sent > 0 {
            "partial"
        } else if parts.contains(&"unknown") {
            "unknown"
        } else {
            "failed"
        };
        statuses.insert(status);
        let parts: Vec<Value> = parts
            .iter()
            .enumerate()
            .map(|(index, status)| json!({"index":index,"status":status}))
            .collect();
        deliveries.push(json!({"operation_id":id,"status":status,"parts":parts}));
    }
    let failure = if lost || execution.is_none() {
        Some("process_lost")
    } else if row.try_get::<Option<bool>, _>("cancelled")? == Some(true) {
        Some("superseded")
    } else {
        row.try_get::<Option<&str>, _>("diagnostic")?.map(code)
    };
    let (state, reason) = if statuses.contains("succeeded") {
        let recovered = failure == Some("process_lost");
        (
            "finished",
            if recovered {
                Some("recovered_sent")
            } else {
                failure
            },
        )
    } else if statuses.contains("partial") {
        ("unknown", Some("partial_delivery"))
    } else if statuses.contains("unknown") {
        ("unknown", Some("delivery_unknown"))
    } else {
        // Told only by a real delivery: a final text without a send, or a refused one, leaves it untold.
        ("failed", Some(failure.unwrap_or("no_delivery")))
    };
    let (requests, calls): (i64, i64) = sqlx::query_as(
        "SELECT (SELECT count(*) FROM model_requests m JOIN activations a ON a.id=m.activation WHERE a.execution=?1),
          (SELECT coalesce(sum(charged),0) FROM tool_charges WHERE execution=?1)",
    )
    .bind(&execution)
    .fetch_one(&mut *db)
    .await?;
    let result = json!({"model_requests":requests,"tool_calls":calls,"messages_sent":messages,"deliveries":deliveries});
    sqlx::query("UPDATE proactive_turns SET state=?,reason=?,result=?,updated=? WHERE id=?")
        .bind(state)
        .bind(reason)
        .bind(result.to_string())
        .bind(now)
        .bind(turn)
        .execute(db)
        .await?;
    Ok(())
}

/// Somebody spoke in this private chat: a notice still under way there gives way to the answer.
pub(super) async fn supersede(db: &mut SqliteConnection, entry: &str) -> Result<()> {
    sqlx::query(
        "UPDATE executions SET cancelled=1,state='held' WHERE state IN('pending','running') AND NOT cancelled
          AND id IN(SELECT execution FROM proactive_turns WHERE state='running' AND entry=?)",
    )
    .bind(entry)
    .execute(db)
    .await?;
    Ok(())
}

struct Watchdog {
    store: Store,
    hub: crate::gateway::qq::Hub,
    signal: Signal,
    seen: checks::Seen,
    absent: HashMap<Key, i64>,
    running: usize,
}
/// Starts the watchdog. Without a chat model there is nobody to tell with, and it does not run.
pub(crate) fn start(
    store: Store,
    hub: crate::gateway::qq::Hub,
) -> Option<tokio::task::JoinHandle<()>> {
    store.main.as_ref()?;
    let watchdog = Watchdog {
        signal: store.active_turns.watchdog.clone(),
        store,
        hub,
        seen: checks::Seen::default(),
        absent: HashMap::new(),
        // A turn an earlier process left running is looked at first.
        running: 1,
    };
    Some(tokio::spawn(watchdog.serve()))
}
impl Watchdog {
    async fn serve(mut self) {
        let mut last: Option<Instant> = None;
        let mut asked = false;
        loop {
            let pace = Pace::now();
            let enabled = !pace.interval.is_zero();
            if enabled && (asked || last.is_none_or(|last| last.elapsed() >= pace.interval)) {
                let started = Instant::now();
                let done = self.round(&pace).await;
                // One failed round is one failed round: the next one tries again.
                let error = done.as_ref().err().map(|error| {
                    let error = error.to_string();
                    code(&error).to_owned()
                });
                if let Some(error) = &error {
                    eprintln!("Watchdog check failed: {error}");
                }
                if !matches!(done, Ok(false)) {
                    last = Some(started);
                }
                self.signal.status.send_modify(|status| {
                    status.last_error_category = error;
                });
            } else if self.running > 0
                && let Err(error) = self.recover().await
            {
                self.attempt_failed(&error);
            }
            self.signal.status.send_modify(|status| {
                status.enabled = Some(enabled);
                status.running = true;
                status.attempts_running = self.running;
            });
            asked = tokio::select! {
                () = self.signal.check.notified() => true,
                () = tokio::time::sleep(POLL) => false,
            };
        }
    }
    fn attempt_failed(&self, error: &crate::Error) {
        let error = error.to_string();
        self.signal.status.send_modify(|status| {
            status.last_attempt_error_category = Some(code(&error).to_owned());
        });
    }
    async fn write(&self, step: Step) -> Result<Value> {
        let cfg = crate::model::profile_store::runtime::current(&self.store)
            .await?
            .ok_or("Main not configured")?;
        super::write(&self.store, &cfg, Change::Watchdog(step)).await
    }

    /// Look, register what changed in one short write, then start the turns that are due. False before an
    /// upgraded store is opened: what it holds from before is settled first.
    async fn round(&mut self, pace: &Pace) -> Result<bool> {
        let unopened: bool = sqlx::query_scalar(crate::upgrade::UNOPENED)
            .fetch_one(self.store.readers())
            .await?;
        if unopened {
            return Ok(false);
        }
        let now = super::now()?;
        let seen = checks::observe(&self.store, &self.hub, now, pace, &mut self.seen).await;
        let known = self.known(&seen).await?;
        let plan = plan(now, pace.window, &seen, &known, &mut self.absent);
        if !plan.is_empty() {
            self.write(Step::Register(plan, now)).await?;
        }
        self.signal.status.send_modify(|status| {
            status.last_check_at = iso(now);
            status.check_errors.clone_from(&seen.errors);
            status.open_issues = seen.present.len();
        });
        self.recover().await?;
        for turn in self.due(now, pace).await? {
            let online = self.reachable(&turn).await?;
            let attempt = Attempt {
                turn,
                now,
                gone: self.absent.keys().cloned().collect(),
                online,
            };
            match self.write(Step::Attempt(attempt)).await {
                Ok(outcome) => self.running += usize::from(outcome == "started"),
                Err(error) => {
                    eprintln!("A watchdog notice could not start");
                    self.attempt_failed(&error);
                }
            }
        }
        Ok(true)
    }

    /// The place the person of this turn is written to, while the Bot there is connected. The App and ACP are
    /// served here and always are.
    async fn reachable(&self, turn: &str) -> Result<Option<(String, String, String)>> {
        let row = sqlx::query(
            "SELECT d.entry,d.stage,r.revision,d.platform,EXISTS(SELECT 1 FROM host_installations i
               WHERE i.platform=d.platform AND i.bot_stage=d.stage AND i.enabled AND i.online) AS served
              FROM proactive_turns t JOIN persons p ON p.id=t.person
              JOIN proactive_routes r ON r.person=coalesce(p.current_root,p.id)
              JOIN proactive_places d ON d.person=r.person AND d.entry=r.entry WHERE t.id=?",
        )
        .bind(turn)
        .fetch_optional(self.store.readers())
        .await?;
        let Some(row) = row else {
            return Ok(None);
        };
        let stage: String = row.try_get("stage")?;
        let online = match row.try_get::<&str, _>("platform")? {
            "qq" => self.hub.session(&stage).is_some(),
            "app" | "acp" => true,
            _ => row.try_get("served")?,
        };
        Ok(if online {
            Some((row.try_get("entry")?, stage, row.try_get("revision")?))
        } else {
            None
        })
    }

    async fn known(&self, seen: &checks::Observation) -> Result<Known> {
        let mut db = self.store.readers().begin().await?;
        let started: Vec<&String> = seen.started_by.values().collect();
        let people: Vec<(String, bool)> = sqlx::query_as(
            "SELECT id,admin FROM persons WHERE enabled AND current_root IS NULL
              AND (admin OR id IN(SELECT value FROM json_each(?)))",
        )
        .bind(serde_json::to_string(&started)?)
        .fetch_all(&mut *db)
        .await?;
        let mut known = Known {
            people: people.into_iter().collect(),
            ..Known::default()
        };
        let rows = sqlx::query(
            "SELECT i.person,i.issue_key,i.turn,coalesce(t.state='failed' AND t.attempts>=?,0) AS spent
              FROM watchdog_issues i LEFT JOIN proactive_turns t ON t.id=i.turn",
        )
        .bind(ATTEMPTS)
        .fetch_all(&mut *db)
        .await?;
        for row in rows {
            let issue = Registered {
                turn: row.try_get("turn")?,
                spent: row.try_get("spent")?,
            };
            known
                .issues
                .insert((row.try_get("person")?, row.try_get("issue_key")?), issue);
        }
        let rows = sqlx::query(
            "SELECT id,person,kind,state='pending' AS pending FROM proactive_turns
              WHERE state IN('pending','running') OR (state='failed' AND attempts<?) ORDER BY created,id",
        )
        .bind(ATTEMPTS)
        .fetch_all(&mut *db)
        .await?;
        for row in rows {
            known.open.insert(
                (row.try_get("person")?, row.try_get("kind")?),
                (row.try_get("id")?, row.try_get("pending")?),
            );
        }
        Ok(known)
    }

    /// Settle every running turn whose run is over.
    async fn recover(&mut self) -> Result<()> {
        let rows = sqlx::query(
            "SELECT t.id,t.execution,(x.id IS NULL OR x.state NOT IN('pending','running') OR x.cancelled) AS over
              FROM proactive_turns t LEFT JOIN executions x ON x.id=t.execution WHERE t.state='running'",
        )
        .fetch_all(self.store.readers())
        .await?;
        self.running = rows.len();
        let live = self.store.active_turns.subscribe();
        for row in rows {
            let run: Option<String> = row.try_get("execution")?;
            // What it has already handed to the platform still gets its receipt.
            let busy = run.is_some_and(|run| live.borrow().contains_key(&run));
            if row.try_get::<bool, _>("over")? && !busy {
                self.write(Step::Settle(row.try_get("id")?, super::now()?))
                    .await?;
                self.running -= 1;
            }
        }
        Ok(())
    }

    /// Turns that wait, or failed once, of people past the least time between two of them; one for each.
    async fn due(&self, now: i64, pace: &Pace) -> Result<Vec<String>> {
        let retry = now - i64::try_from(pace.interval.as_millis()).unwrap_or(i64::MAX);
        let rows: Vec<(String, String)> = sqlx::query_as(
            "SELECT t.id,t.person FROM proactive_turns t
              WHERE (t.state='pending' OR (t.state='failed' AND t.attempts<?1 AND t.updated<=?2))
               AND NOT EXISTS(SELECT 1 FROM proactive_turns r WHERE r.person=t.person AND r.state='running')
               AND coalesce((SELECT max(started) FROM proactive_turns s WHERE s.person=t.person)<=?3,1)
              ORDER BY t.created,t.id",
        )
        .bind(ATTEMPTS)
        .bind(retry)
        .bind(now - pace.pause)
        .fetch_all(self.store.readers())
        .await?;
        let mut people = HashSet::new();
        Ok(rows
            .into_iter()
            .filter(|(_, person)| people.insert(person.clone()))
            .map(|(turn, _)| turn)
            .collect())
    }
}

/// What health adds to the loop's own status: the turns that are not over, and the last one that ran.
pub(crate) async fn health(store: &Store, db: &mut SqliteConnection) -> Result<Value> {
    let mut health = store.active_turns.watchdog.status();
    let open: Vec<(String, Option<String>, i64)> = sqlx::query_as(
        "SELECT state,reason,count(*) FROM proactive_turns WHERE state IN('pending','running')
          OR (state='failed' AND attempts<?) GROUP BY state,reason ORDER BY state,reason",
    )
    .bind(ATTEMPTS)
    .fetch_all(&mut *db)
    .await?;
    let last: Option<(String, Option<String>)> = sqlx::query_as(
        "SELECT state,reason FROM proactive_turns WHERE started IS NOT NULL ORDER BY started DESC LIMIT 1",
    )
    .fetch_optional(db)
    .await?;
    health["open_turns"] = open
        .into_iter()
        .map(|(state, reason, count)| json!({"state":state,"reason":reason,"count":count}))
        .collect();
    health["last_turn"] = json!(last.map(|(state, reason)| json!({"state":state,"reason":reason})));
    Ok(health)
}

/// The scene of a running notice, on whatever platform, while its person may still be told there.
pub(crate) async fn home(
    db: &mut SqliteConnection,
    exec: &str,
) -> Result<crate::host::personal::delivery::Route> {
    let row = sqlx::query(
        "SELECT d.entry,d.stage,d.actor_stage,d.platform,d.target,d.bot,t.window
        FROM executions x JOIN proactive_turns p ON p.origin=x.origin AND p.state='running'
        JOIN persons raw ON raw.id=p.person
        JOIN proactive_routes r ON r.person=coalesce(raw.current_root,raw.id) AND r.enabled
          AND r.entry=p.entry AND r.revision=p.route_revision
        JOIN proactive_places d ON d.person=r.person AND d.entry=r.entry AND (d.admin OR p.kind='own_tasks')
        JOIN main_turns t ON t.execution=x.id AND t.conversation=d.entry
        JOIN main_windows w ON w.conversation=d.entry AND w.generation=t.window
        WHERE x.id=? AND NOT x.cancelled",
    )
    .bind(exec)
    .fetch_optional(db)
    .await?
    .ok_or("proactive_recipient_changed")?;
    Ok(crate::host::personal::delivery::Route {
        entry: row.try_get("entry")?,
        platform: row.try_get("platform")?,
        stage: row.try_get("stage")?,
        binding: Some(row.try_get("actor_stage")?),
        native: row.try_get("target")?,
        bot: row.try_get("bot")?,
        generation: row.try_get("window")?,
        revision: None,
    })
}
/// The same where QQ carries it.
pub(crate) async fn route(db: &mut SqliteConnection, exec: &str) -> Result<Route> {
    let home = home(db, exec).await?;
    if home.platform != "qq" {
        return Err("no QQ receiver".into());
    }
    Ok(Route {
        entry: home.entry,
        stage: home.stage,
        target: home.native.parse()?,
        private_stage: home.binding,
        group: false,
        window: home.generation,
        revision: None,
    })
}

/// Whether a call only reads. A report reads; it changes nothing.
fn reads(name: &str, payload: &str) -> bool {
    let action = || {
        serde_json::from_str::<Value>(payload)
            .ok()
            .and_then(|call| call["action"].as_str().map(str::to_owned))
            .unwrap_or_default()
    };
    match name {
        "read_chat" | "search_memory" | "web_search" | "read_webpage" | "find_contacts"
        | "get_members" | "get_schedules" | "view_file" | "get_environment" | "read_command"
        | "read_result" => true,
        "browser" => matches!(action().as_str(), "snapshot" | "screenshot"),
        "computer" => matches!(
            action().as_str(),
            "screenshot" | "resume" | "zoom" | "elements"
        ),
        _ => false,
    }
}
/// Why a report may not make this call. A turn about a person's own tasks may not read either: it runs as SELF,
/// whose reads are not limited to what that person may see.
pub(super) async fn refusal(
    db: &mut SqliteConnection,
    exec: &str,
    name: &str,
    payload: &str,
) -> Result<Option<&'static str>> {
    let denied = match name {
        "send" => {
            let material: Value = serde_json::from_str(payload)?;
            let home = home(db, exec).await?;
            let target = match stored_target(material.get("target"))? {
                None => return Ok(None),
                Some(Stored::Target(target)) => Canonical::resolve(db, target).await?,
                Some(Stored::Canonical(target)) => target,
                Some(Stored::Legacy { .. }) => return Ok(Some("permission_denied")),
            };
            if target.matches(db, &home.entry).await? {
                return Ok(None);
            }
            "permission_denied"
        }
        "get_tasks" | "manage_task" | "start_subtask" | "message_task" | "wait" => {
            "work_control_unavailable"
        }
        _ if reads(name, payload) => {
            let own: bool = sqlx::query_scalar(
                "SELECT EXISTS(SELECT 1 FROM executions x JOIN proactive_turns p ON p.origin=x.origin
                  WHERE x.id=? AND p.kind='own_tasks')",
            )
            .bind(exec)
            .fetch_one(db)
            .await?;
            if !own {
                return Ok(None);
            }
            "report_only_source"
        }
        _ => "report_only_source",
    };
    Ok(Some(denied))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn interval_is_independent_of_self() {
        let interval = |value: Option<&str>| {
            let set: Vec<_> = value
                .map(|value| ("WATCHDOG_CHECK_INTERVAL_SECONDS", value))
                .into_iter()
                .collect();
            crate::settings::given(&set).map(|read| read.work.watchdog_interval.as_secs())
        };
        assert_eq!(interval(None).unwrap(), 300);
        assert_eq!(interval(Some("0")).unwrap(), 0);
        assert_eq!(interval(Some("17")).unwrap(), 17);
        assert!(interval(Some("-5")).is_err());
    }

    const PACE: Pace = Pace {
        interval: Duration::from_secs(300),
        window: 900,
        pause: 1800,
        ratio: 0.8,
        cap: 100,
    };

    #[test]
    fn an_error_is_told_once_it_lasts_and_another_one_starts_over() {
        let mut seen = checks::Seen::default();
        let mut look = |now, error: Option<&str>| {
            let mut found = checks::Observation::default();
            let facts = vec![(
                "runtime_work",
                true,
                Some(("maintenance", error.map(str::to_owned))),
            )];
            checks::loops(facts, now, &PACE, &mut seen, &mut found);
            let key = "loop_error:runtime_work:maintenance:A";
            (found.present.contains_key(key), found.unknown(key))
        };
        assert_eq!(look(0, Some("A")), (false, true));
        assert_eq!(look(450, Some("B")), (false, false));
        assert_eq!(look(900, Some("A")), (false, true));
        assert_eq!(look(1800, Some("A")), (true, false));
        assert_eq!(look(1801, None), (false, false));
    }

    #[test]
    fn a_problem_gone_for_less_than_the_window_is_the_same_one() {
        let key = "loop_stopped:media".to_owned();
        let mut known = Known::default();
        known.people.insert("admin".into(), true);
        known.issues.insert(
            ("admin".into(), key.clone()),
            Registered {
                turn: Some("told".into()),
                spent: false,
            },
        );
        let mut absent = HashMap::new();
        let mut look = |now, present: bool, unknown: bool| {
            let mut seen = checks::Observation::default();
            if present {
                seen.present.insert(key.clone(), json!({}));
            }
            if unknown {
                seen.undetermined.insert("loop_".into());
            }
            let plan = plan(now, 900, &seen, &known, &mut absent);
            (plan.deletes.len(), plan.batches.len())
        };
        assert_eq!(look(0, false, false), (0, 0));
        assert_eq!(look(800, true, false), (0, 0));
        assert_eq!(look(1000, false, false), (0, 0));
        assert_eq!(look(1950, false, true), (0, 0));
        assert_eq!(look(1950, false, false), (1, 0));
    }

    #[test]
    fn only_the_person_who_asked_hears_of_their_own_task_and_only_when_it_is_new() {
        let mut seen = checks::Observation::default();
        let key = "work_failed:w:3";
        seen.present
            .insert(key.into(), json!({"work_id":"w","revision":3,"code":"x"}));
        seen.started_by.insert(key.into(), "person".into());
        let mut known = Known::default();
        known.people.insert("admin".into(), true);
        known.people.insert("person".into(), false);
        let first = plan(0, 900, &seen, &known, &mut HashMap::new());
        let told: Vec<(&str, &str)> = first
            .inserts
            .iter()
            .map(|(person, key, _)| (person.as_str(), key.as_str()))
            .collect();
        assert_eq!(told, [("admin", key), ("person", "own_work_failed:w:3")]);
        assert_eq!(first.inserts[1].2, json!({"work_id":"w","revision":3}));
        known.issues.insert(
            ("admin".into(), key.into()),
            Registered {
                turn: Some("told".into()),
                spent: false,
            },
        );
        assert!(plan(0, 900, &seen, &known, &mut HashMap::new()).is_empty());
    }
}
