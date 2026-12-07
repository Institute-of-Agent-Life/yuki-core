//! Layered memory P1 and P2.1 (upstream 0162, 0163, 0165; #685, #687, #689, #699, #739).
//!
//! Two derived views of the facts, both keyed by fact number and both rebuildable from them:
//! the resident core sets (a group's, and SELF's principles) and one episode index row per
//! audience (a private chat's person root, or a group). Every row changes only through this
//! module's `apply`, inside the single writer's transaction; each change compares the owner,
//! revision and lock it was planned against. Rendering reads, never writes, and re-checks every
//! listed fact, so a fact that is forgotten, superseded or whose evidence no longer fits the
//! audience leaves the prompt at the next turn.
use crate::{Result, store::Store};
use chrono::{DateTime, NaiveDate, SecondsFormat, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Row, SqliteConnection};
use std::collections::{BTreeMap, HashMap, HashSet};

const MAX_SET: usize = 10;
const MAX_EXPLICIT: usize = 30;
const RECENT: usize = 15;
const MEMORABLE: usize = 10;
const TAIL_LINES: usize = 20;
/// Audiences one write transaction rebuilds; a run or a plan over many audiences takes several.
const BATCH: usize = 16;
const DEFAULT_ZONE: &str = "Asia/Shanghai";
const HEADER: &str = "常驻记忆（少量稳定条目；其余记忆用 search_memory 查，可按 fact 编号读取。条目之间冲突时以编号大的为准，并说明存在冲突）";
const UNTITLED: &str = "（未命名经历）";
const CLAIMED: &str =
    "run_claimed: a finish holds this run; finish --take-over resumes one that stopped mid-way";
/// Explicit memory: an explicit attribution, or a fact the person's own `/ai memory add` created
/// (upstream's explicit source). Read from the rows, so facts written before this reader count too.
const EXPLICIT: &str = "(a.authority='explicit' OR f.created_execution IN(SELECT execution FROM memory_command_events))";

#[derive(Clone, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum Audience {
    Private(String),
    Space(String),
}
impl Audience {
    fn kind(&self) -> &'static str {
        match self {
            Audience::Private(_) => "private",
            Audience::Space(_) => "space",
        }
    }
    fn id(&self) -> &str {
        match self {
            Audience::Private(id) | Audience::Space(id) => id,
        }
    }
    fn label(&self) -> String {
        format!("{}:{}", self.kind(), self.id())
    }
    fn parse(kind: &str, id: &str) -> Result<Self> {
        match kind {
            "private" => Ok(Audience::Private(id.into())),
            "space" => Ok(Audience::Space(id.into())),
            _ => Err(format!("unknown audience kind {kind}").into()),
        }
    }
}

#[derive(clap::Subcommand, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum Resident {
    /// The core set of a group or of SELF.
    Show {
        #[arg(long)]
        space: Option<String>,
        #[arg(long = "self")]
        own: bool,
    },
    /// The resident segment this entry's next turn renders.
    Render {
        #[arg(long)]
        entry: String,
    },
    /// Write the owner's core set (comma-separated fact numbers, in order) and hold it.
    Set {
        #[arg(long)]
        space: Option<String>,
        #[arg(long = "self")]
        own: bool,
        #[arg(long)]
        facts: String,
    },
    /// Hand a group's core set back to the Dream selection.
    Unlock {
        #[arg(long)]
        space: Option<String>,
        #[arg(long = "self")]
        own: bool,
    },
    /// Due groups and the oldest pending candidate, as UTC.
    Status,
}

#[derive(clap::Subcommand, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum Episodes {
    /// The index and the new episodes this entry's next turn renders.
    Render {
        #[arg(long)]
        entry: String,
    },
    /// The audience's row: impressions, window size, months, lock and revision.
    Show {
        #[arg(long)]
        entry: String,
    },
    /// Write the owner's impressions (at most 10, visible here now) and lock the row.
    Set {
        #[arg(long)]
        entry: String,
        #[arg(long)]
        facts: String,
    },
    Lock {
        #[arg(long)]
        entry: String,
    },
    Unlock {
        #[arg(long)]
        entry: String,
    },
    /// A plan for one audience or all; writes nothing.
    Generate {
        #[arg(long)]
        entry: Option<String>,
        #[arg(long)]
        all: bool,
    },
    /// Write each planned row generated at the current snapshot whose owner, revision and lock still match
    /// an unlocked row.
    Apply { plan: String },
    /// Rewrite one episode's title in place.
    SetTitle { fact: i64, text: String },
}

#[derive(clap::Subcommand, Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub enum Dream {
    /// Start a run at the current fact snapshot; records each audience's base and returns its pool and room.
    Begin,
    /// Stage part of a running run, published by nothing until finish:
    /// {"episodes": {label: {"offered"?, "selected", "reason"}}, "resident": {space: {"offered", "selected"}}}.
    Stage { run: String, outcome: String },
    /// Finish a run: {"status", "episodes", "resident"}; claims it, stages the rest, then publishes what still
    /// matches. One finish holds a run at a time; --take-over resumes one that stopped mid-way.
    Finish {
        run: String,
        outcome: String,
        #[arg(long)]
        #[serde(default)]
        take_over: bool,
    },
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Selection {
    #[serde(default)]
    offered: Option<Vec<i64>>,
    selected: Vec<i64>,
    reason: String,
}
/// What staging keeps of a selection: the offered prefix, the choice and whether a reason was given. Never
/// the reason's text, which no erasure reaches there.
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Chosen {
    offered: Option<Vec<i64>>,
    selected: Vec<i64>,
    reasoned: bool,
}
impl From<Selection> for Chosen {
    fn from(s: Selection) -> Self {
        Chosen {
            reasoned: !s.reason.trim().is_empty(),
            offered: s.offered,
            selected: s.selected,
        }
    }
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Outcome {
    #[serde(default)]
    status: Option<String>,
    #[serde(default)]
    episodes: BTreeMap<String, Selection>,
    #[serde(default)]
    resident: BTreeMap<String, Picked>,
}
/// A group's Dream choice (A1 ResidentSelection.select): the prefix of its unseen candidates the comparison
/// was offered, and the set chosen from the kept facts and that prefix.
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Picked {
    offered: Vec<i64>,
    selected: Vec<i64>,
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Planned {
    owner: String,
    base_revision: i64,
    base_locked: bool,
    through: i64,
    recent: Vec<i64>,
    pool: Vec<i64>,
    generated: Vec<i64>,
    memorable: Vec<i64>,
}
#[derive(Clone, Serialize, Deserialize)]
struct Plans {
    plans: Vec<Planned>,
}

pub enum Change {
    ResidentSet {
        owner: Option<String>,
        facts: Vec<i64>,
    },
    ResidentUnlock {
        owner: Option<String>,
    },
    EpisodesSet {
        entry: String,
        facts: Vec<i64>,
        zone: String,
    },
    EpisodesLock {
        entry: String,
        locked: bool,
    },
    EpisodesApply {
        plans: Vec<Planned>,
        zone: String,
    },
    SetTitle {
        fact: i64,
        text: String,
    },
    DreamBegin {
        zone: String,
    },
    DreamClaim {
        run: String,
        take_over: bool,
    },
    /// A step of a running run: `claim` names the finish it belongs to, or none for a stage step.
    DreamSets {
        run: String,
        claim: Option<String>,
        sets: BTreeMap<String, Picked>,
    },
    DreamStage {
        run: String,
        claim: Option<String>,
        after: (String, String),
        outcome: Box<Outcome>,
        all: bool,
        zone: String,
    },
    DreamPublish {
        run: String,
        claim: String,
        status: String,
        zone: String,
    },
}

fn now() -> String {
    DateTime::<Utc>::from(std::time::SystemTime::now()).to_rfc3339_opts(SecondsFormat::Secs, true)
}
fn numbers(list: &str) -> Result<Vec<i64>> {
    list.split(',')
        .filter(|s| !s.trim().is_empty())
        .map(|s| Ok(s.trim().parse::<i64>()?))
        .collect()
}
fn zone(store: &Store) -> String {
    store
        .main
        .as_ref()
        .and_then(|m| m.timezone.clone())
        .unwrap_or_else(|| DEFAULT_ZONE.into())
}

pub async fn resident(store: &Store, command: Resident) -> Result<Value> {
    match command {
        Resident::Show { space, own } => {
            let owner = owner_of(space, own)?;
            let mut tx = store.readers().begin().await?;
            Ok(json!({"owner":owner_label(&owner),"core_set":load_set(&mut tx, &owner).await?}))
        }
        Resident::Render { entry } => {
            let mut tx = store.readers().begin().await?;
            let aud = audience(&mut tx, &entry).await?;
            render_resident(&mut tx, &aud).await
        }
        Resident::Set { space, own, facts } => {
            let owner = owner_of(space, own)?;
            store
                .write(change(Change::ResidentSet {
                    owner,
                    facts: numbers(&facts)?,
                }))
                .await
        }
        Resident::Unlock { space, own } => {
            let owner = owner_of(space, own)?;
            store.write(change(Change::ResidentUnlock { owner })).await
        }
        Resident::Status => {
            let mut tx = store.readers().begin().await?;
            resident_status(&mut tx).await
        }
    }
}

pub async fn episodes(store: &Store, command: Episodes) -> Result<Value> {
    let zone = zone(store);
    match command {
        Episodes::Render { entry } => {
            let mut tx = store.readers().begin().await?;
            let aud = audience(&mut tx, &entry).await?;
            Ok(render_index(&mut tx, &aud, &zone).await?.json())
        }
        Episodes::Show { entry } => {
            let mut tx = store.readers().begin().await?;
            let aud = audience(&mut tx, &entry).await?;
            let row = load_row(&mut tx, &aud).await?;
            let facts = load(
                &mut tx,
                &zone,
                Scope::Numbers(
                    row.iter()
                        .flat_map(|r| r.memorable.iter().map(|m| m.fact_id))
                        .collect(),
                ),
            )
            .await?;
            Ok(match row {
                None => json!({"owner":aud.label(),"row":null}),
                Some(r) => {
                    json!({"owner":aud.label(),"memorable":r.memorable.iter().map(|m|json!({"fact_id":m.fact_id,"date":facts.get(&m.fact_id).map(|f|f.day.to_string()),"since":m.since,"source":m.source})).collect::<Vec<_>>(),
                    "window":r.recent.len().min(RECENT),"pending":r.recent.len().saturating_sub(RECENT),"months":r.months,"through":r.through,"locked":r.locked,"revision":r.revision,"as_of":r.as_of})
                }
            })
        }
        Episodes::Set { entry, facts } => {
            store
                .write(change(Change::EpisodesSet {
                    entry,
                    facts: numbers(&facts)?,
                    zone,
                }))
                .await
        }
        Episodes::Lock { entry } => {
            store
                .write(change(Change::EpisodesLock {
                    entry,
                    locked: true,
                }))
                .await
        }
        Episodes::Unlock { entry } => {
            store
                .write(change(Change::EpisodesLock {
                    entry,
                    locked: false,
                }))
                .await
        }
        Episodes::Generate { entry, all } => {
            if all == entry.is_some() {
                return Err("generate takes either --entry or --all".into());
            }
            let mut tx = store.readers().begin().await?;
            generate(&mut tx, entry.as_deref(), &zone).await
        }
        Episodes::Apply { plan } => {
            let plans: Plans = serde_json::from_str(&plan)?;
            let (mut applied, mut rejected) = (vec![], vec![]);
            for batch in plans.plans.chunks(BATCH) {
                let done = store
                    .write(change(Change::EpisodesApply {
                        plans: batch.to_vec(),
                        zone: zone.clone(),
                    }))
                    .await?;
                applied.extend(done["applied"].as_array().cloned().unwrap_or_default());
                rejected.extend(done["rejected"].as_array().cloned().unwrap_or_default());
            }
            Ok(json!({"applied":applied,"rejected":rejected}))
        }
        Episodes::SetTitle { fact, text } => {
            store.write(change(Change::SetTitle { fact, text })).await
        }
    }
}

pub async fn dream(store: &Store, command: Dream) -> Result<Value> {
    let zone = zone(store);
    match command {
        Dream::Begin => store.write(change(Change::DreamBegin { zone })).await,
        Dream::Stage { run, outcome } => {
            let outcome: Outcome = serde_json::from_str(&outcome)?;
            if outcome.status.is_some() {
                return Err("a stage step has no status; finish names it".into());
            }
            let mut staged = stage(store, &run, None, outcome, false, &zone).await?;
            staged["run"] = json!(run);
            Ok(staged)
        }
        Dream::Finish {
            run,
            outcome,
            take_over,
        } => {
            let outcome: Outcome = serde_json::from_str(&outcome)?;
            let status = outcome.status.clone().unwrap_or_default();
            if !matches!(status.as_str(), "completed" | "partial_failed" | "failed") {
                return Err("a run finishes completed, partial_failed or failed".into());
            }
            // The run is this finish's before anything is restaged; every later step names the claim.
            let claimed = store
                .write(change(Change::DreamClaim {
                    run: run.clone(),
                    take_over,
                }))
                .await?;
            let claim = claimed["claim"].as_str().ok_or("claim missing")?.to_owned();
            // A failed run publishes nothing it staged.
            let staged = if status == "failed" {
                json!({"locked":[],"batches":0})
            } else {
                stage(store, &run, Some(claim.as_str()), outcome, true, &zone).await?
            };
            let mut done = store
                .write(change(Change::DreamPublish {
                    run,
                    claim,
                    status,
                    zone,
                }))
                .await?;
            done["locked"] = staged["locked"].clone();
            done["batches"] = staged["batches"].clone();
            done["took_over"] = claimed["took_over"].clone();
            Ok(done)
        }
    }
}

/// Stage a run's sets, then its audiences in batches of short transactions, each after the last audience the
/// one before it read: a stage step only the audiences it names; finish every one, each with the selection it
/// names or one staged before.
async fn stage(
    store: &Store,
    run: &str,
    claim: Option<&str>,
    outcome: Outcome,
    all: bool,
    zone: &str,
) -> Result<Value> {
    let sets = store
        .write(change(Change::DreamSets {
            run: run.into(),
            claim: claim.map(Into::into),
            sets: outcome.resident.clone(),
        }))
        .await?;
    let outcome = Box::new(outcome);
    let mut total = json!({"staged":0,"deferred":[],"rejected":[],"conflicts":[],"locked":[]});
    let (mut after, mut batches) = ((String::new(), String::new()), 0);
    loop {
        let done = store
            .write(change(Change::DreamStage {
                run: run.into(),
                claim: claim.map(Into::into),
                after: after.clone(),
                outcome: outcome.clone(),
                all,
                zone: zone.into(),
            }))
            .await?;
        batches += 1;
        total["staged"] =
            json!(total["staged"].as_i64().unwrap_or(0) + done["staged"].as_i64().unwrap_or(0));
        for key in ["deferred", "rejected", "conflicts", "locked"] {
            let mut items = total[key].as_array().cloned().unwrap_or_default();
            items.extend(done[key].as_array().cloned().unwrap_or_default());
            total[key] = json!(items);
        }
        match serde_json::from_value::<Option<(String, String)>>(done["next"].clone())? {
            Some(next) => after = next,
            None => break,
        }
    }
    total["batches"] = json!(batches);
    total["resident"] = sets;
    Ok(total)
}

fn change(change: Change) -> crate::store::Mutation {
    crate::store::Mutation::Memory(Box::new(super::Change::Layers(Box::new(change))))
}

pub async fn apply(conn: &mut SqliteConnection, change: &Change) -> Result<Value> {
    match change {
        Change::ResidentSet { owner, facts } => {
            let set = write_set(conn, owner, facts, "owner", None).await?;
            Ok(json!({"owner":owner_label(owner),"core_set":set}))
        }
        Change::ResidentUnlock { owner } => {
            let Some(space) = owner else {
                return Err("SELF principles are written by the owner only".into());
            };
            let done = sqlx::query("UPDATE memory_resident_sets SET source='dream',updated_at=? WHERE owner_kind='space' AND owner_space=? AND source='owner'")
                .bind(now()).bind(space).execute(&mut *conn).await?;
            Ok(json!({"owner":owner_label(owner),"unlocked":done.rows_affected()==1}))
        }
        Change::EpisodesSet { entry, facts, zone } => set_memorable(conn, entry, facts, zone).await,
        Change::EpisodesLock { entry, locked } => {
            let aud = audience(conn, entry).await?;
            // A lock change is a change: a plan or a run that saw the row before it no longer applies.
            let done = sqlx::query("UPDATE memory_episode_indexes SET revision=revision+(locked!=?1),locked=?1,updated_at=?2 WHERE owner_kind=?3 AND owner_id=?4")
                .bind(locked).bind(now()).bind(aud.kind()).bind(aud.id()).execute(&mut *conn).await?;
            if done.rows_affected() != 1 {
                return Err(format!("no_index_row: {}", aud.label()).into());
            }
            let row = load_row(conn, &aud).await?.ok_or("no_index_row")?;
            Ok(json!({"owner":aud.label(),"locked":row.locked,"revision":row.revision}))
        }
        Change::EpisodesApply { plans, zone } => apply_plans(conn, plans, zone).await,
        Change::SetTitle { fact, text } => {
            let title = super::metadata::normalize(text);
            if title.is_empty() {
                return Err("an episode title needs text".into());
            }
            let done = sqlx::query("UPDATE memory_facts SET title=? WHERE number=? AND status='active' AND id IN(SELECT fact FROM extract_fact_details WHERE kind='episode')")
                .bind(&title).bind(fact).execute(&mut *conn).await?;
            if done.rows_affected() != 1 {
                return Err(format!("fact {fact} is no active episode").into());
            }
            Ok(json!({"fact_id":fact,"title":title}))
        }
        Change::DreamBegin { zone } => dream_begin(conn, zone).await,
        Change::DreamClaim { run, take_over } => {
            let held = sqlx::query_scalar::<_, Option<String>>(
                "SELECT claim FROM memory_dream_runs WHERE id=? AND status='running'",
            )
            .bind(run)
            .fetch_optional(&mut *conn)
            .await?
            .ok_or("no running Dream run of that ID")?;
            if held.is_some() && !take_over {
                return Err(CLAIMED.into());
            }
            let claim = crate::identity::new_id(conn).await?;
            sqlx::query("UPDATE memory_dream_runs SET claim=? WHERE id=?")
                .bind(&claim)
                .bind(run)
                .execute(&mut *conn)
                .await?;
            Ok(json!({"run":run,"claim":claim,"took_over":held.is_some()}))
        }
        Change::DreamSets { run, claim, sets } => {
            running(conn, run, claim.as_deref()).await?;
            for (space, picked) in sets {
                sqlx::query("INSERT INTO memory_dream_sets(run,space,offered,fact_numbers) VALUES(?,?,?,?) ON CONFLICT(run,space) DO UPDATE SET offered=excluded.offered,fact_numbers=excluded.fact_numbers")
                    .bind(run).bind(space).bind(serde_json::to_string(&picked.offered)?).bind(serde_json::to_string(&picked.selected)?).execute(&mut *conn).await?;
            }
            Ok(
                json!({"staged":sets.keys().map(|s| owner_label(&Some(s.clone()))).collect::<Vec<_>>()}),
            )
        }
        Change::DreamStage {
            run,
            claim,
            after,
            outcome,
            all,
            zone,
        } => dream_stage(conn, run, claim.as_deref(), after, outcome, *all, zone).await,
        Change::DreamPublish {
            run,
            claim,
            status,
            zone,
        } => dream_publish(conn, run, claim, status, zone).await,
    }
}

/// The audience of an entry: a private chat's counterpart person root, or the group's space.
async fn audience(conn: &mut SqliteConnection, entry: &str) -> Result<Audience> {
    let row = sqlx::query("SELECT n.scope,n.space,coalesce(p.current_root,p.id) AS root FROM entries n LEFT JOIN assignments s ON s.id=n.actor_stage LEFT JOIN persons p ON p.id=s.original_person WHERE n.id=?")
        .bind(entry).fetch_optional(&mut *conn).await?.ok_or("unknown entry")?;
    if row.try_get::<String, _>("scope")? == "private" {
        Ok(Audience::Private(
            row.try_get::<Option<String>, _>("root")?
                .ok_or("private entry without a person")?,
        ))
    } else {
        Ok(Audience::Space(row.try_get("space")?))
    }
}

/// One fact as the layers judge it; every condition comes back as a column.
#[derive(Clone)]
struct Fact {
    number: i64,
    scope: String,
    body: String,
    title: Option<String>,
    day: NaiveDate,
    active: bool,
    explicit: bool,
    /// Episode, active, unexpired, not a third party's: what an index row may keep listing.
    listable: bool,
    /// Listable and shown now: conflict clear and the subject enabled. Hiding is reversible.
    eligible: bool,
    /// Resident conditions: active, clear, unexpired, a fact or preference, a person fact not a third party's.
    resident: bool,
    subject_root: Option<String>,
    space: Option<String>,
    visibility: String,
    visible_root: Option<String>,
    visible_space: Option<String>,
}
impl Fact {
    fn key(&self) -> (NaiveDate, i64) {
        (self.day, self.number)
    }
    fn month(&self) -> String {
        self.day.format("%Y-%m").to_string()
    }
    /// Audiences whose index may list this episode.
    fn owners(&self) -> Vec<Audience> {
        let mut owners = vec![];
        if matches!(self.scope.as_str(), "person" | "person_group") {
            owners.extend(self.subject_root.clone().map(Audience::Private));
        }
        if matches!(self.scope.as_str(), "group" | "person_group") {
            owners.extend(self.space.clone().map(Audience::Space));
        }
        if self.scope == "self" {
            match self.visibility.as_str() {
                "private" => owners.extend(self.visible_root.clone().map(Audience::Private)),
                "group" => owners.extend(self.visible_space.clone().map(Audience::Space)),
                _ => {}
            }
        }
        owners
    }
    /// A SELF principle shown to this audience.
    fn self_visible(&self, aud: &Audience) -> bool {
        self.visibility == "global"
            || match aud {
                Audience::Private(p) => {
                    self.visibility == "private" && self.visible_root.as_deref() == Some(p)
                }
                Audience::Space(g) => {
                    self.visibility == "group" && self.visible_space.as_deref() == Some(g)
                }
            }
    }
}

enum Scope {
    Numbers(Vec<i64>),
    Explicit(String),
    Episodes,
    EpisodesAbove(Vec<i64>, i64),
    Candidates,
}

async fn load(conn: &mut SqliteConnection, zone: &str, scope: Scope) -> Result<HashMap<i64, Fact>> {
    let (filter, list, bound): (String, String, i64) = match &scope {
        Scope::Numbers(n) => (
            "f.number IN(SELECT value FROM json_each(?))".into(),
            serde_json::to_string(n)?,
            0,
        ),
        Scope::Explicit(root) => (
            format!("f.person IN(SELECT id FROM persons WHERE coalesce(current_root,id)=?) AND {EXPLICIT}"),
            root.clone(),
            0,
        ),
        Scope::Episodes => (
            "f.status='active' AND d.kind='episode' AND ?=?".into(),
            String::new(),
            0,
        ),
        Scope::EpisodesAbove(n, through) => (
            "d.kind='episode' AND (f.number IN(SELECT value FROM json_each(?)) OR f.number>?)".into(),
            serde_json::to_string(n)?,
            *through,
        ),
        Scope::Candidates => (
            "f.status='active' AND f.kind='group' AND coalesce(d.kind,'fact') IN('fact','preference') AND ?=?".into(),
            String::new(),
            0,
        ),
    };
    let sql = format!(
        "SELECT f.number,f.kind AS scope,f.status,f.title,f.space,f.visibility,coalesce(v.body,'') AS body,coalesce(d.kind,'fact') AS mkind,
          strftime('%Y-%m-%dT%H:%M:%SZ',coalesce(d.valid_from,(SELECT created_at FROM memory_versions WHERE fact=f.id AND revision=1))) AS at,
          (d.valid_until IS NULL OR julianday(d.valid_until)>julianday('now')) AS unexpired,a.authority,{EXPLICIT} AS explicit,
          NOT EXISTS(SELECT 1 FROM memory_conflict_flags c WHERE c.fact=f.id AND ((c.role='original' AND f.status='active') OR (c.role='alternative' AND f.status='retracted'))) AS clear,
          (f.person IS NULL OR (p.enabled AND r.enabled)) AS enabled,coalesce(p.current_root,p.id) AS subject_root,
          vn.space AS visible_space,coalesce(vp.current_root,vp.id) AS visible_root
         FROM memory_facts f JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
         LEFT JOIN extract_fact_details d ON d.fact=f.id LEFT JOIN memory_attributions a ON a.fact=f.id
         LEFT JOIN persons p ON p.id=f.person LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         LEFT JOIN entries vn ON vn.id=f.visibility_entry LEFT JOIN assignments vs ON vs.id=vn.actor_stage LEFT JOIN persons vp ON vp.id=vs.original_person
         WHERE {filter}"
    );
    let mut query = sqlx::query(&sql).bind(&list);
    if matches!(scope, Scope::EpisodesAbove(..)) {
        query = query.bind(bound);
    } else if matches!(scope, Scope::Episodes | Scope::Candidates) {
        query = query.bind(String::new());
    }
    let tz = zone
        .parse::<chrono_tz::Tz>()
        .map_err(|e| format!("time zone {zone}: {e}"))?;
    let mut facts = HashMap::new();
    for row in query.fetch_all(&mut *conn).await? {
        let at: Option<String> = row.try_get("at")?;
        let day = at
            .and_then(|at| DateTime::parse_from_rfc3339(&at).ok())
            .map(|at| at.with_timezone(&tz).date_naive())
            .unwrap_or_default();
        let scope: String = row.try_get("scope")?;
        let mkind: String = row.try_get("mkind")?;
        let authority: Option<String> = row.try_get("authority")?;
        let active = row.try_get::<String, _>("status")? == "active";
        let unexpired: bool = row.try_get("unexpired")?;
        let clear: bool = row.try_get("clear")?;
        let enabled: bool = row.try_get("enabled")?;
        let not_third = authority.as_deref() != Some("third_party");
        let listable = active && mkind == "episode" && unexpired && not_third;
        let person = matches!(scope.as_str(), "person" | "person_group");
        let fact = Fact {
            number: row.try_get("number")?,
            body: row.try_get("body")?,
            title: row.try_get("title")?,
            day,
            active,
            explicit: row.try_get("explicit")?,
            listable,
            eligible: listable && clear && enabled,
            resident: active
                && clear
                && unexpired
                && matches!(mkind.as_str(), "fact" | "preference")
                && (!person || (not_third && enabled)),
            subject_root: row.try_get("subject_root")?,
            space: row.try_get("space")?,
            visibility: row.try_get("visibility")?,
            visible_root: row.try_get("visible_root")?,
            visible_space: row.try_get("visible_space")?,
            scope,
        };
        facts.insert(fact.number, fact);
    }
    Ok(facts)
}

/// Where one evidence row came from: a direct chat event or a tool or run receipt, and its conversation.
struct Origin {
    direct: bool,
    private: bool,
    root: Option<String>,
    space: Option<String>,
}
async fn origins(
    conn: &mut SqliteConnection,
    numbers: impl IntoIterator<Item = i64>,
) -> Result<HashMap<i64, Vec<Origin>>> {
    let wanted: Vec<i64> = numbers.into_iter().collect();
    let mut found: HashMap<i64, Vec<Origin>> = HashMap::new();
    if wanted.is_empty() {
        return Ok(found);
    }
    let rows = sqlx::query("SELECT f.number,e.kind='event' AS direct,n.scope='private' AS private,coalesce(p.current_root,p.id) AS root,n.space
        FROM memory_evidence e JOIN memory_facts f ON f.id=e.fact JOIN entries n ON n.id=e.entry
        LEFT JOIN assignments s ON s.id=n.actor_stage LEFT JOIN persons p ON p.id=s.original_person
        WHERE f.number IN(SELECT value FROM json_each(?))")
        .bind(serde_json::to_string(&wanted)?).fetch_all(&mut *conn).await?;
    for row in rows {
        found
            .entry(row.try_get("number")?)
            .or_default()
            .push(Origin {
                direct: row.try_get("direct")?,
                private: row.try_get("private")?,
                root: row.try_get("root")?,
                space: row.try_get("space")?,
            });
    }
    Ok(found)
}

/// The evidence rule: a private chat never shows another person's private chat; a group shows only
/// facts whose every evidence row is a direct chat event in that group.
fn evidence_fits(aud: &Audience, evidence: &[Origin]) -> bool {
    match aud {
        Audience::Private(p) => !evidence
            .iter()
            .any(|o| o.private && o.root.as_deref() != Some(p)),
        Audience::Space(g) => {
            !evidence.is_empty()
                && evidence
                    .iter()
                    .all(|o| o.direct && !o.private && o.space.as_deref() == Some(g))
        }
    }
}

/// A group's core-set rule, shared by the pending list, the writer and rendering: a resident fact of
/// this group whose every evidence row is a direct chat event in it.
fn group_fits(f: &Fact, space: &str, evidence: &HashMap<i64, Vec<Origin>>) -> bool {
    f.resident
        && f.scope == "group"
        && f.space.as_deref() == Some(space)
        && evidence_fits(
            &Audience::Space(space.into()),
            evidence.get(&f.number).map_or(&[][..], |e| e),
        )
}

/// One step along each chain: a rewrite that supersedes it (same episode), else the fact it was merged into.
async fn steps(conn: &mut SqliteConnection, numbers: &[i64]) -> Result<HashMap<i64, (i64, bool)>> {
    let list = serde_json::to_string(numbers)?;
    let mut found = HashMap::new();
    for row in sqlx::query("SELECT o.number AS origin,max(n.number) AS next FROM memory_attributions a JOIN memory_facts n ON n.id=a.fact JOIN memory_facts o ON o.id=a.supersedes WHERE o.number IN(SELECT value FROM json_each(?)) GROUP BY o.number")
        .bind(&list).fetch_all(&mut *conn).await?
    {
        found.insert(row.try_get::<i64, _>("origin")?, (row.try_get::<i64, _>("next")?, true));
    }
    for row in sqlx::query("SELECT s.number AS origin,t.number AS next FROM memory_equivalences m JOIN memory_facts s ON s.id=m.source JOIN memory_facts t ON t.id=m.target WHERE s.number IN(SELECT value FROM json_each(?))")
        .bind(&list).fetch_all(&mut *conn).await?
    {
        found.entry(row.try_get::<i64, _>("origin")?).or_insert((row.try_get::<i64, _>("next")?, false));
    }
    Ok(found)
}

/// Each listed number's current active fact and whether every step was a rewrite of the same one.
/// A chain that ends without an active fact (forgotten, retracted without successor) is absent.
async fn current(
    conn: &mut SqliteConnection,
    zone: &str,
    listed: &[i64],
    facts: &mut HashMap<i64, Fact>,
) -> Result<HashMap<i64, (i64, bool)>> {
    let missing: Vec<i64> = listed
        .iter()
        .copied()
        .filter(|n| !facts.contains_key(n))
        .collect();
    if !missing.is_empty() {
        facts.extend(load(conn, zone, Scope::Numbers(missing)).await?);
    }
    let mut resolved = HashMap::new();
    let mut frontier: HashMap<i64, (i64, bool, HashSet<i64>)> = HashMap::new();
    for &n in listed {
        if facts.get(&n).is_some_and(|f| f.active) {
            resolved.insert(n, (n, true));
        } else {
            frontier.insert(n, (n, true, HashSet::from([n])));
        }
    }
    while !frontier.is_empty() {
        let at: Vec<i64> = frontier.values().map(|(at, _, _)| *at).collect();
        let next = steps(conn, &at).await?;
        let unseen: Vec<i64> = next
            .values()
            .map(|(n, _)| *n)
            .filter(|n| !facts.contains_key(n))
            .collect();
        if !unseen.is_empty() {
            facts.extend(load(conn, zone, Scope::Numbers(unseen)).await?);
        }
        let mut advanced = HashMap::new();
        for (origin, (at, same, mut walked)) in frontier {
            let Some(&(following, rewrite)) = next.get(&at) else {
                continue;
            };
            if !walked.insert(following) {
                continue;
            }
            if facts.get(&following).is_some_and(|f| f.active) {
                resolved.insert(origin, (following, same && rewrite));
            } else {
                advanced.insert(origin, (following, same && rewrite, walked));
            }
        }
        frontier = advanced;
    }
    Ok(resolved)
}

// ------------------------------------------------------------------ resident (P1)

fn owner_of(space: Option<String>, own: bool) -> Result<Option<String>> {
    match (space, own) {
        (Some(space), false) if !space.trim().is_empty() => Ok(Some(space)),
        (None, true) => Ok(None),
        _ => Err("name either --space or --self".into()),
    }
}
fn owner_label(owner: &Option<String>) -> String {
    owner
        .as_ref()
        .map_or_else(|| "self".into(), |s| format!("space:{s}"))
}

async fn load_set(conn: &mut SqliteConnection, owner: &Option<String>) -> Result<Value> {
    let row = sqlx::query("SELECT fact_numbers,source,considered_through,revision,selected_at FROM memory_resident_sets WHERE owner_kind=? AND coalesce(owner_space,'')=?")
        .bind(if owner.is_some() { "space" } else { "self" }).bind(owner.clone().unwrap_or_default())
        .fetch_optional(&mut *conn).await?;
    Ok(match row {
        None => Value::Null,
        Some(r) => {
            json!({"fact_ids":serde_json::from_str::<Value>(r.try_get("fact_numbers")?)?,"source":r.try_get::<String,_>("source")?,
            "considered_through":r.try_get::<i64,_>("considered_through")?,"revision":r.try_get::<i64,_>("revision")?,"selected_at":r.try_get::<Option<String>,_>("selected_at")?})
        }
    })
}
async fn listed_set(conn: &mut SqliteConnection, owner: &Option<String>) -> Result<Vec<i64>> {
    let set = load_set(conn, owner).await?;
    Ok(serde_json::from_value(set["fact_ids"].clone()).unwrap_or_default())
}

/// Validate in the writer, then write: at most 10 distinct facts the owner owns, each meeting the
/// resident conditions now; a group's also fit its evidence rule. Dream never writes an owner's set.
async fn write_set(
    conn: &mut SqliteConnection,
    owner: &Option<String>,
    wanted: &[i64],
    source: &str,
    through: Option<i64>,
) -> Result<Value> {
    if owner.is_none() && source != "owner" {
        return Err("SELF principles are written by the owner only".into());
    }
    if wanted.len() > MAX_SET {
        return Err(format!("at most {MAX_SET} facts per owner").into());
    }
    if let Some(space) = owner
        && !valid_owner(conn, &Audience::Space(space.clone())).await?
    {
        return Err(format!("owner_invalid: space:{space}").into());
    }
    if wanted.iter().collect::<HashSet<_>>().len() != wanted.len() {
        return Err("duplicate fact IDs".into());
    }
    let facts = load(conn, DEFAULT_ZONE, Scope::Numbers(wanted.to_vec())).await?;
    let evidence = origins(conn, wanted.iter().copied()).await?;
    let invalid: Vec<String> = wanted
        .iter()
        .filter(|n| {
            !facts.get(n).is_some_and(|f| match owner {
                Some(space) => group_fits(f, space, &evidence),
                None => f.resident && f.scope == "self",
            })
        })
        .map(|n| n.to_string())
        .collect();
    if !invalid.is_empty() {
        return Err(format!("facts not eligible for this owner: {}", invalid.join(",")).into());
    }
    let (kind, space) = (
        if owner.is_some() { "space" } else { "self" },
        owner.clone().unwrap_or_default(),
    );
    let row = sqlx::query("SELECT fact_numbers,source FROM memory_resident_sets WHERE owner_kind=? AND coalesce(owner_space,'')=?")
        .bind(kind).bind(&space).fetch_optional(&mut *conn).await?;
    let list = serde_json::to_string(wanted)?;
    let at = now();
    match row {
        Some(r) => {
            if source == "dream" && r.try_get::<String, _>("source")? == "owner" {
                return Err("resident_set_locked_by_owner".into());
            }
            let changed = serde_json::from_str::<Vec<i64>>(r.try_get("fact_numbers")?)? != wanted;
            sqlx::query("UPDATE memory_resident_sets SET fact_numbers=?,source=?,revision=revision+?,considered_through=coalesce(?,considered_through),selected_at=?,updated_at=? WHERE owner_kind=? AND coalesce(owner_space,'')=?")
                .bind(&list).bind(source).bind(i64::from(changed)).bind(through).bind(&at).bind(&at).bind(kind).bind(&space).execute(&mut *conn).await?;
        }
        None => {
            sqlx::query("INSERT INTO memory_resident_sets(owner_kind,owner_space,fact_numbers,source,considered_through,revision,selected_at,created_at,updated_at) VALUES(?,?,?,?,?,1,?,?,?)")
                .bind(kind).bind(owner).bind(&list).bind(source).bind(through.unwrap_or(0)).bind(&at).bind(&at).bind(&at).execute(&mut *conn).await?;
        }
    }
    load_set(conn, owner).await
}

async fn render_resident(conn: &mut SqliteConnection, aud: &Audience) -> Result<Value> {
    let mut lists = vec![];
    let mut explicit = vec![];
    let mut facts = HashMap::new();
    if let Audience::Space(space) = aud {
        lists.push(("[本群]", listed_set(conn, &Some(space.clone())).await?));
    }
    let principles = listed_set(conn, &None).await?;
    if let Audience::Private(root) = aud {
        let found = load(conn, DEFAULT_ZONE, Scope::Explicit(root.clone())).await?;
        explicit = found
            .values()
            .filter(|f| f.resident && f.explicit)
            .map(|f| f.number)
            .collect();
        explicit.sort();
        facts.extend(found);
    }
    lists.push(("[我自己的原则]", principles));
    let all: Vec<i64> = lists.iter().flat_map(|(_, l)| l.iter().copied()).collect();
    let current = current(conn, DEFAULT_ZONE, &all, &mut facts).await?;
    let wanted: Vec<i64> = current
        .values()
        .map(|(n, _)| *n)
        .chain(explicit.iter().copied())
        .collect();
    let evidence = origins(conn, wanted).await?;
    let fits = |f: &Fact| evidence_fits(aud, evidence.get(&f.number).map_or(&[][..], |e| e));
    let mut sections: Vec<(&str, Vec<i64>, usize, String)> = vec![];
    let mut omitted = 0;
    if matches!(aud, Audience::Private(_)) {
        let shown: Vec<i64> = explicit
            .iter()
            .copied()
            .filter(|n| fits(&facts[n]))
            .collect();
        omitted = shown.len().saturating_sub(MAX_EXPLICIT);
        let note = if omitted > 0 {
            format!("（另有 {omitted} 条明确记忆未常驻，可用 search_memory 查）")
        } else {
            String::new()
        };
        sections.push(("[对方明确要求记住的]", shown, MAX_EXPLICIT, note));
    }
    for (title, list) in &lists {
        let picked = list
            .iter()
            .filter_map(|n| current.get(n).map(|(c, _)| *c))
            .filter(|c| {
                let f = &facts[c];
                match (title.starts_with("[本群"), aud) {
                    (true, Audience::Space(g)) => group_fits(f, g, &evidence),
                    _ => f.resident && fits(f) && f.scope == "self" && f.self_visible(aud),
                }
            })
            .collect();
        sections.push((title, picked, MAX_SET, String::new()));
    }
    let (mut seen, mut lines, mut rendered) = (HashSet::new(), vec![], vec![]);
    for (title, candidates, cap, note) in sections {
        let entries: Vec<i64> = candidates
            .into_iter()
            .filter(|n| seen.insert(*n))
            .take(cap)
            .collect();
        if entries.is_empty() {
            continue;
        }
        lines.push(title.to_string());
        for n in &entries {
            lines.push(format!(
                "- {}（fact:{n}）",
                super::metadata::normalize(&facts[n].body)
            ));
        }
        rendered.extend(entries);
        if !note.is_empty() {
            lines.push(note);
        }
    }
    let text = if lines.is_empty() {
        String::new()
    } else {
        format!("{HEADER}\n{}", lines.join("\n"))
    };
    Ok(json!({"text":text,"fact_ids":rendered,"omitted_explicit":omitted}))
}

/// Each group's resident candidates in number order: its active facts and preferences that fit the writer's
/// rule. Explicit ones are the group's pinned reference, never chosen.
async fn candidates(conn: &mut SqliteConnection) -> Result<BTreeMap<String, Vec<i64>>> {
    let found = load(conn, DEFAULT_ZONE, Scope::Candidates).await?;
    let evidence = origins(conn, found.keys().copied()).await?;
    let mut by_space: BTreeMap<String, Vec<i64>> = BTreeMap::new();
    for f in found.values().filter(|f| !f.explicit) {
        if let Some(space) = &f.space
            && group_fits(f, space, &evidence)
        {
            by_space.entry(space.clone()).or_default().push(f.number);
        }
    }
    by_space.values_mut().for_each(|list| list.sort());
    Ok(by_space)
}

/// A group's set against its candidates (A1 ResidentQueue.review): the considered watermark, the listed
/// facts still candidates, and the candidates above the watermark not listed, in number order.
struct Review {
    held: bool,
    through: i64,
    listed: Vec<i64>,
    kept: Vec<i64>,
    unseen: Vec<i64>,
}
async fn review(conn: &mut SqliteConnection, space: &str, candidates: &[i64]) -> Result<Review> {
    let set = load_set(conn, &Some(space.into())).await?;
    let through = set["considered_through"].as_i64().unwrap_or(0);
    let listed: Vec<i64> = serde_json::from_value(set["fact_ids"].clone()).unwrap_or_default();
    let kept: Vec<i64> = listed
        .iter()
        .copied()
        .filter(|n| candidates.contains(n))
        .collect();
    let unseen = candidates
        .iter()
        .copied()
        .filter(|n| *n > through && !kept.contains(n))
        .collect();
    Ok(Review {
        held: set["source"] == "owner",
        through,
        listed,
        kept,
        unseen,
    })
}

/// A Dream choice for one group, held to what the run could offer: a prefix of the unseen candidates its
/// snapshot covers, and a set from the kept facts and that prefix. The considered watermark moves through
/// the last offered candidate only, so one the comparison never saw stays pending (A1 L446-464).
async fn dream_set(
    conn: &mut SqliteConnection,
    space: &str,
    picked: &Picked,
    snapshot: i64,
    candidates: &[i64],
) -> Result<Value> {
    let r = review(conn, space, candidates).await?;
    let unseen: Vec<i64> = r.unseen.into_iter().filter(|n| *n <= snapshot).collect();
    if !unseen.starts_with(&picked.offered) {
        return Err(format!("offered_not_a_prefix: {:?} of {unseen:?}", picked.offered).into());
    }
    if let Some(n) = picked
        .selected
        .iter()
        .find(|n| !r.kept.contains(n) && !picked.offered.contains(n))
    {
        return Err(format!("not_offered: {n}").into());
    }
    let through = picked
        .offered
        .last()
        .map_or(r.through, |n| r.through.max(*n));
    write_set(
        conn,
        &Some(space.into()),
        &picked.selected,
        "dream",
        Some(through),
    )
    .await
}

/// Groups due for the Dream selection, each with its kept facts and unseen candidates: unlocked, with an
/// unseen candidate or a listed entry no longer a candidate (cleanup). The oldest pending time is an unseen
/// candidate's creation, as UTC.
async fn resident_status(conn: &mut SqliteConnection) -> Result<Value> {
    let mut by_space = candidates(conn).await?;
    for space in sqlx::query_scalar::<_, String>(
        "SELECT owner_space FROM memory_resident_sets WHERE owner_kind='space' AND source='dream'",
    )
    .fetch_all(&mut *conn)
    .await?
    {
        by_space.entry(space).or_default();
    }
    let (mut due, mut pending, mut oldest): (Vec<String>, Vec<Value>, Option<String>) =
        (vec![], vec![], None);
    for (space, list) in &by_space {
        let r = review(conn, space, list).await?;
        if r.held || (r.unseen.is_empty() && r.kept.len() == r.listed.len()) {
            continue;
        }
        let owner = format!("space:{space}");
        pending.push(json!({"owner":owner,"kept":r.kept,"unseen":r.unseen}));
        due.push(owner);
        let first: Option<String> = sqlx::query_scalar("SELECT strftime('%Y-%m-%dT%H:%M:%SZ',min(v.created_at)) FROM memory_versions v JOIN memory_facts f ON f.id=v.fact WHERE v.revision=1 AND f.number IN(SELECT value FROM json_each(?))")
            .bind(serde_json::to_string(&r.unseen)?).fetch_one(&mut *conn).await?;
        oldest = match (oldest, first) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (a, b) => a.or(b),
        };
    }
    let mut sets = vec![];
    for row in
        sqlx::query("SELECT owner_space FROM memory_resident_sets ORDER BY owner_kind,owner_space")
            .fetch_all(&mut *conn)
            .await?
    {
        let owner: Option<String> = row.try_get("owner_space")?;
        sets.push(json!({"owner":owner_label(&owner),"core_set":load_set(conn, &owner).await?}));
    }
    Ok(json!({"due_owners":due,"pending":pending,"oldest_pending_at":oldest,"sets":sets}))
}

// ------------------------------------------------------------------ episode index (P2.1)

#[derive(Clone, PartialEq, Serialize, Deserialize)]
struct Memorable {
    fact_id: i64,
    since: String,
    source: String,
}
#[derive(Clone)]
struct IndexRow {
    recent: Vec<i64>,
    memorable: Vec<Memorable>,
    months: BTreeMap<String, i64>,
    through: i64,
    locked: bool,
    revision: i64,
    as_of: Option<String>,
}
impl IndexRow {
    fn window(&self) -> &[i64] {
        &self.recent[self.recent.len().saturating_sub(RECENT)..]
    }
}
async fn load_row(conn: &mut SqliteConnection, aud: &Audience) -> Result<Option<IndexRow>> {
    let row = sqlx::query("SELECT * FROM memory_episode_indexes WHERE owner_kind=? AND owner_id=?")
        .bind(aud.kind())
        .bind(aud.id())
        .fetch_optional(&mut *conn)
        .await?;
    row.map(|r| decode(&r)).transpose()
}
fn decode(r: &sqlx::sqlite::SqliteRow) -> Result<IndexRow> {
    Ok(IndexRow {
        recent: serde_json::from_str(r.try_get("recent")?)?,
        memorable: serde_json::from_str(r.try_get("memorable")?)?,
        months: serde_json::from_str(r.try_get("months")?)?,
        through: r.try_get("through")?,
        locked: r.try_get("locked")?,
        revision: r.try_get("revision")?,
        as_of: r.try_get("as_of")?,
    })
}
/// Every current row: a private row whose person has been merged into another root is never read again.
async fn load_rows(conn: &mut SqliteConnection) -> Result<BTreeMap<Audience, IndexRow>> {
    let mut rows = BTreeMap::new();
    for r in sqlx::query("SELECT i.* FROM memory_episode_indexes i LEFT JOIN persons p ON p.id=i.owner_id WHERE i.owner_kind='space' OR (p.id IS NOT NULL AND p.current_root IS NULL)")
        .fetch_all(&mut *conn).await?
    {
        rows.insert(Audience::parse(r.try_get("owner_kind")?, r.try_get("owner_id")?)?, decode(&r)?);
    }
    Ok(rows)
}
/// The tail's start for an audience without a row: the newest finished run's snapshot.
async fn watermark(conn: &mut SqliteConnection) -> Result<i64> {
    Ok(sqlx::query_scalar("SELECT coalesce((SELECT snapshot FROM memory_dream_runs WHERE status IN('completed','partial_failed') ORDER BY completed_at DESC,rowid DESC LIMIT 1),0)")
        .fetch_one(&mut *conn).await?)
}
async fn max_number(conn: &mut SqliteConnection) -> Result<i64> {
    Ok(
        sqlx::query_scalar("SELECT coalesce(max(number),0) FROM memory_facts")
            .fetch_one(&mut *conn)
            .await?,
    )
}

struct Rendered {
    index_text: String,
    recent_text: String,
    memorable: Vec<i64>,
    window: Vec<i64>,
    recent: Vec<i64>,
    through: i64,
}
impl Rendered {
    fn json(&self) -> Value {
        json!({"index_text":self.index_text,"recent_text":self.recent_text,"memorable":self.memorable,"window":self.window,"recent":self.recent,"through":self.through})
    }
}

async fn render_index(conn: &mut SqliteConnection, aud: &Audience, zone: &str) -> Result<Rendered> {
    let row = load_row(conn, aud).await?;
    let through = match &row {
        Some(r) => r.through,
        None => watermark(conn).await?,
    };
    let memorable: Vec<i64> = row
        .iter()
        .flat_map(|r| r.memorable.iter().map(|m| m.fact_id))
        .collect();
    let window: Vec<i64> = row
        .as_ref()
        .map(|r| r.window().to_vec())
        .unwrap_or_default();
    let mut listed = memorable.clone();
    listed.extend(window.iter().copied().filter(|n| !memorable.contains(n)));
    let mut facts = load(conn, zone, Scope::EpisodesAbove(listed.clone(), through)).await?;
    let current = current(conn, zone, &listed, &mut facts).await?;
    let wanted: Vec<i64> = current
        .values()
        .map(|(n, _)| *n)
        .chain(
            facts
                .values()
                .filter(|f| f.number > through)
                .map(|f| f.number),
        )
        .collect();
    let evidence = origins(conn, wanted).await?;
    let roots = Roots::load(conn, through).await?;
    let shown = |n: i64| {
        facts.get(&n).is_some_and(|f| {
            f.eligible
                && f.owners().contains(aud)
                && evidence_fits(aud, evidence.get(&n).map_or(&[][..], |e| e))
        })
    };
    let mut kept: Vec<i64> = vec![];
    for n in &memorable {
        if let Some(&(c, _)) = current.get(n)
            && shown(c)
            && !kept.contains(&c)
        {
            kept.push(c);
        }
    }
    let mut recent_kept: Vec<i64> = vec![];
    for n in &window {
        if let Some(&(c, same)) = current.get(n)
            && same
            && shown(c)
            && !kept.contains(&c)
            && !recent_kept.contains(&c)
        {
            recent_kept.push(c);
        }
    }
    let by_key = |list: &mut Vec<i64>| list.sort_by_key(|n| facts[n].key());
    by_key(&mut kept);
    by_key(&mut recent_kept);
    let indexed: HashSet<i64> = kept.iter().chain(&recent_kept).copied().collect();
    // New since the watermark by the episode it started from: a rewrite of an archived episode is not new.
    let mut tail: Vec<i64> = facts
        .values()
        .filter(|f| roots.of(f.number) > through && !indexed.contains(&f.number))
        .map(|f| f.number)
        .filter(|n| shown(*n))
        .collect();
    by_key(&mut tail);
    let tz = zone
        .parse::<chrono_tz::Tz>()
        .map_err(|e| format!("time zone {zone}: {e}"))?;
    let as_of = row
        .as_ref()
        .and_then(|r| r.as_of.as_deref())
        .and_then(|a| DateTime::parse_from_rfc3339(a).ok())
        .map(|a| a.with_timezone(&tz).date_naive());
    let line = |n: &i64, year: Option<i32>| {
        let f = &facts[n];
        let title = f
            .title
            .as_deref()
            .map(super::metadata::normalize)
            .filter(|t| !t.is_empty())
            .unwrap_or_else(|| UNTITLED.into());
        let day = if year.is_none_or(|y| y == chrono::Datelike::year(&f.day)) {
            f.day.format("%m-%d").to_string()
        } else {
            f.day.to_string()
        };
        format!("- {day} {title}（fact:{n}）")
    };
    let months: Vec<(String, i64)> = row
        .iter()
        .flat_map(|r| {
            r.months
                .iter()
                .filter(|(_, c)| **c > 0)
                .map(|(m, c)| (m.clone(), *c))
        })
        .collect();
    let mut index = vec![];
    if !kept.is_empty() || !recent_kept.is_empty() || !months.is_empty() {
        let year = as_of.map(|d| chrono::Datelike::year(&d));
        let stamp = as_of
            .map(|d| format!("截至 {} 的每日整理。", d.format("%m-%d")))
            .unwrap_or_default();
        index.push(format!("经历目录（{stamp}每行一件可以想起的事，用 search_memory(fact_id=编号) 读全文；其余经历只给每月条数，可用 search_memory 的 since/until 按时间查）"));
        if !kept.is_empty() {
            index.push("[长期印象]".into());
            index.extend(kept.iter().map(|n| line(n, year)));
        }
        if !recent_kept.is_empty() {
            index.push("[最近的经历]".into());
            index.extend(recent_kept.iter().map(|n| line(n, year)));
        }
        if !months.is_empty() {
            index.push("[其余]".into());
            index.extend(months.iter().map(|(m, c)| format!("- {m}：共 {c} 条")));
        }
    }
    let listed_tail = &tail[tail.len().saturating_sub(TAIL_LINES)..];
    let mut recent = vec![];
    if !listed_tail.is_empty() {
        recent.push("今天新记下的经历（还没进入目录）".to_string());
        if tail.len() > listed_tail.len() {
            recent.push(format!(
                "（另有 {} 条，可用 search_memory 查）",
                tail.len() - listed_tail.len()
            ));
        }
        recent.extend(listed_tail.iter().map(|n| line(n, None)));
    }
    Ok(Rendered {
        index_text: index.join("\n"),
        recent_text: recent.join("\n"),
        memorable: kept,
        window: recent_kept,
        recent: listed_tail.to_vec(),
        through,
    })
}

/// The segments of one Main turn: the system tail (resident segment, then the index) and the new
/// episodes for the current inputs. P1 and P2.1 render and degrade separately; only the audience
/// they share fails both. Every fact shown becomes the turn's dependency in the writer transaction
/// that keeps its request, as a tool read does, so erasing its source cleans that request.
pub(crate) async fn turn(
    conn: &mut SqliteConnection,
    exec: &str,
    entry: &str,
    zone: &str,
) -> Result<(String, String)> {
    let aud = audience(conn, entry).await?;
    let mut shown: Vec<i64> = vec![];
    let resident = match render_resident(conn, &aud).await {
        Ok(r) => {
            shown.extend(serde_json::from_value::<Vec<i64>>(r["fact_ids"].clone())?);
            r["text"].as_str().unwrap_or("").to_owned()
        }
        Err(e) => {
            eprintln!("memory_resident_render_failed: {e}");
            String::new()
        }
    };
    let (index, recent) = match render_index(conn, &aud, zone).await {
        Ok(r) => {
            shown.extend(r.memorable.iter().chain(&r.window).chain(&r.recent));
            (r.index_text, r.recent_text)
        }
        Err(e) => {
            eprintln!("memory_episode_index_render_failed: {e}");
            Default::default()
        }
    };
    let ids: Vec<String> = sqlx::query_scalar(
        "SELECT id FROM memory_facts WHERE number IN(SELECT value FROM json_each(?))",
    )
    .bind(serde_json::to_string(&shown)?)
    .fetch_all(&mut *conn)
    .await?;
    for id in ids {
        super::tools::bind_sources(conn, exec, &id).await?;
    }
    let tail: Vec<String> = [resident, index]
        .into_iter()
        .filter(|s| !s.is_empty())
        .collect();
    Ok((tail.join("\n\n"), recent))
}

/// Every active episode and, per audience, the ones it shows (sorted by date, then number) and the
/// ones a row keeps through a reversible hiding.
struct Visible {
    facts: HashMap<i64, Fact>,
    by: BTreeMap<Audience, Vec<i64>>,
    kept: BTreeMap<Audience, Vec<i64>>,
}
async fn visible(conn: &mut SqliteConnection, zone: &str) -> Result<Visible> {
    let facts = load(conn, zone, Scope::Episodes).await?;
    let evidence = origins(conn, facts.keys().copied()).await?;
    let mut ordered: Vec<&Fact> = facts.values().filter(|f| f.listable).collect();
    ordered.sort_by_key(|f| f.key());
    let (mut by, mut kept): (BTreeMap<Audience, Vec<i64>>, BTreeMap<Audience, Vec<i64>>) =
        (BTreeMap::new(), BTreeMap::new());
    for f in ordered {
        for owner in f.owners() {
            if evidence_fits(&owner, evidence.get(&f.number).map_or(&[][..], |e| e)) {
                kept.entry(owner.clone()).or_default().push(f.number);
                if f.eligible {
                    by.entry(owner).or_default().push(f.number);
                }
            }
        }
    }
    Ok(Visible { facts, by, kept })
}
impl Visible {
    fn months(&self, aud: &Audience, listed: &HashSet<i64>, upto: i64) -> BTreeMap<String, i64> {
        let mut months = BTreeMap::new();
        for n in self
            .by
            .get(aud)
            .into_iter()
            .flatten()
            .filter(|n| !listed.contains(n) && **n <= upto)
        {
            *months.entry(self.facts[n].month()).or_default() += 1;
        }
        months
    }
    fn sort(&self, list: &mut [i64]) {
        list.sort_by_key(|n| self.facts.get(n).map(|f| f.key()));
    }
}

struct Content {
    recent: Vec<i64>,
    memorable: Vec<Memorable>,
    months: BTreeMap<String, i64>,
    through: i64,
    locked: bool,
}
fn content(
    vis: &Visible,
    aud: &Audience,
    memorable: Vec<Memorable>,
    recent: Vec<i64>,
    through: i64,
    locked: bool,
) -> Content {
    let mut listed: HashSet<i64> = memorable.iter().map(|m| m.fact_id).collect();
    listed.extend(&recent[recent.len().saturating_sub(RECENT)..]);
    Content {
        months: vis.months(aud, &listed, through),
        recent,
        memorable,
        through,
        locked,
    }
}
async fn write_row(conn: &mut SqliteConnection, aud: &Audience, c: &Content) -> Result<i64> {
    let at = now();
    sqlx::query("INSERT INTO memory_episode_indexes(owner_kind,owner_id,recent,memorable,months,through,locked,revision,as_of,created_at,updated_at) VALUES(?,?,?,?,?,?,?,1,?,?,?)
        ON CONFLICT(owner_kind,owner_id) DO UPDATE SET recent=excluded.recent,memorable=excluded.memorable,months=excluded.months,through=excluded.through,locked=excluded.locked,revision=revision+1,as_of=excluded.as_of,updated_at=excluded.updated_at")
        .bind(aud.kind()).bind(aud.id()).bind(serde_json::to_string(&c.recent)?).bind(serde_json::to_string(&c.memorable)?).bind(serde_json::to_string(&c.months)?)
        .bind(c.through).bind(c.locked).bind(&at).bind(&at).bind(&at).execute(&mut *conn).await?;
    Ok(load_row(conn, aud)
        .await?
        .ok_or("index row missing after write")?
        .revision)
}

/// One audience before any comparison: impressions (successors applied, invisible ones dropped), S
/// (the recent list by root plus the new episodes, sorted), and what is hidden only reversibly.
struct Plan {
    aud: Audience,
    row: Option<IndexRow>,
    memorable: Vec<Memorable>,
    recent: Vec<i64>,
    hidden: HashSet<i64>,
}
impl Plan {
    fn leavers(&self) -> &[i64] {
        &self.recent[..self.recent.len().saturating_sub(RECENT)]
    }
    fn offerable(&self) -> Vec<i64> {
        self.leavers()
            .iter()
            .copied()
            .filter(|n| !self.hidden.contains(n))
            .collect()
    }
    fn window(&self) -> Vec<i64> {
        self.recent[self.recent.len().saturating_sub(RECENT)..].to_vec()
    }
    fn locked(&self) -> bool {
        self.row.as_ref().is_some_and(|r| r.locked)
    }
    fn impressions(&self) -> Vec<i64> {
        self.memorable
            .iter()
            .map(|m| m.fact_id)
            .filter(|n| !self.hidden.contains(n))
            .collect()
    }
    /// Impressions hidden only reversibly: kept, unseen, and still counted among the ten.
    fn held(&self) -> Vec<Memorable> {
        self.memorable
            .iter()
            .filter(|m| self.hidden.contains(&m.fact_id))
            .cloned()
            .collect()
    }
    fn room(&self) -> usize {
        MEMORABLE.saturating_sub(self.held().len())
    }
    fn pool(&self, vis: &Visible) -> Vec<i64> {
        let mut pool: Vec<i64> = self
            .impressions()
            .into_iter()
            .chain(self.offerable())
            .collect();
        vis.sort(&mut pool);
        pool
    }
    fn revision(&self) -> i64 {
        self.row.as_ref().map_or(0, |r| r.revision)
    }
}

/// Rewrites above `floor`, each back to the episode it rewrites: an episode is new only when the
/// episode it started from is. Equivalences are not rewrites and stay out of this.
struct Roots {
    chain: HashMap<i64, i64>,
    floor: i64,
}
impl Roots {
    async fn load(conn: &mut SqliteConnection, floor: i64) -> Result<Self> {
        let mut chain = HashMap::new();
        for r in sqlx::query("SELECT n.number AS next,o.number AS origin FROM memory_attributions a JOIN memory_facts n ON n.id=a.fact JOIN memory_facts o ON o.id=a.supersedes WHERE n.number>?")
            .bind(floor).fetch_all(&mut *conn).await?
        {
            chain.insert(r.try_get("next")?, r.try_get("origin")?);
        }
        Ok(Roots { chain, floor })
    }
    fn of(&self, n: i64) -> i64 {
        let mut at = n;
        while at > self.floor
            && let Some(&up) = self.chain.get(&at)
        {
            at = up;
        }
        at
    }
}

/// Every audience a run keeps: current rows, and audiences with a new episode. An episode is new when its
/// root (followed back through rewrites) is above the row's through, or without a row above the read
/// watermark at begin (`mark`); nothing above the snapshot is new in this run.
async fn prepare(
    conn: &mut SqliteConnection,
    zone: &str,
    run: &Run,
) -> Result<(Vec<Plan>, Visible)> {
    let Run {
        snapshot,
        floor,
        mark,
    } = *run;
    let rows = load_rows(conn).await?;
    let roots = Roots::load(conn, floor).await?;
    let mut vis = visible(conn, zone).await?;
    let listed: Vec<i64> = rows
        .values()
        .flat_map(|r| {
            r.memorable
                .iter()
                .map(|m| m.fact_id)
                .chain(r.recent.iter().copied())
        })
        .collect();
    let current = current(conn, zone, &listed, &mut vis.facts).await?;
    let is_new = |n: i64, through: i64| n <= snapshot && roots.of(n) > through;
    let mut owners: Vec<Audience> = rows.keys().cloned().collect();
    owners.extend(
        vis.by
            .iter()
            .filter(|(a, ids)| !rows.contains_key(*a) && ids.iter().any(|n| is_new(*n, mark)))
            .map(|(a, _)| a.clone()),
    );
    owners.sort();
    let mut plans = vec![];
    for aud in owners {
        let row = rows.get(&aud).cloned();
        let through = row.as_ref().map_or(mark, |r| r.through);
        let kept: HashSet<i64> = vis.kept.get(&aud).into_iter().flatten().copied().collect();
        let mut memorable: Vec<Memorable> = vec![];
        for m in row.iter().flat_map(|r| r.memorable.iter()) {
            if let Some(&(c, _)) = current.get(&m.fact_id)
                && kept.contains(&c)
                && !memorable.iter().any(|x| x.fact_id == c)
            {
                memorable.push(Memorable {
                    fact_id: c,
                    ..m.clone()
                });
            }
        }
        let impressions: HashSet<i64> = memorable.iter().map(|m| m.fact_id).collect();
        let mut recent: Vec<i64> = vec![];
        for n in row.iter().flat_map(|r| r.recent.iter()) {
            if let Some(&(c, same)) = current.get(n)
                && same
                && kept.contains(&c)
                && !impressions.contains(&c)
                && !recent.contains(&c)
            {
                recent.push(c);
            }
        }
        for n in vis.kept.get(&aud).into_iter().flatten() {
            if is_new(*n, through) && !impressions.contains(n) && !recent.contains(n) {
                recent.push(*n);
            }
        }
        vis.sort(&mut recent);
        memorable.sort_by_key(|m| vis.facts.get(&m.fact_id).map(|f| f.key()));
        let shown: HashSet<i64> = vis.by.get(&aud).into_iter().flatten().copied().collect();
        let hidden = impressions
            .iter()
            .chain(&recent)
            .copied()
            .filter(|n| !shown.contains(n))
            .collect();
        plans.push(Plan {
            aud,
            row,
            memorable,
            recent,
            hidden,
        });
    }
    Ok((plans, vis))
}

/// A running run: its snapshot, the watermark rewrites are followed back to, and the read watermark at begin,
/// where audiences without a row start.
#[derive(Clone, Copy)]
struct Run {
    snapshot: i64,
    floor: i64,
    mark: i64,
}

/// The running run as `claim` holds it: a finish's steps name its claim, a stage step none. So a stage step
/// is refused while a finish holds the run, and a finish whose claim was taken over goes no further.
async fn running(conn: &mut SqliteConnection, run: &str, claim: Option<&str>) -> Result<Run> {
    let (snapshot, floor, mark, held): (i64, i64, i64, Option<String>) = sqlx::query_as(
        "SELECT snapshot,floor,mark,claim FROM memory_dream_runs WHERE id=? AND status='running'",
    )
    .bind(run)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or("no running Dream run of that ID")?;
    if held.as_deref() != claim {
        return Err(match claim {
            None => CLAIMED,
            Some(_) => "claim_lost: another finish took this run over",
        }
        .into());
    }
    Ok(Run {
        snapshot,
        floor,
        mark,
    })
}

async fn dream_begin(conn: &mut SqliteConnection, zone: &str) -> Result<Value> {
    // A caller that stopped mid-run can finish it (finish restages every audience) or fail it.
    if let Some(run) =
        sqlx::query_scalar::<_, String>("SELECT id FROM memory_dream_runs WHERE status='running'")
            .fetch_optional(&mut *conn)
            .await?
    {
        return Err(format!("a Dream run is already running: {run}").into());
    }
    let snapshot = max_number(conn).await?;
    // Audiences without a row read from the newest finished run, so their new episodes are the ones above
    // it, whatever other rows hold; rewrites are followed back to the lowest watermark anyone reads from.
    let mark = watermark(conn).await?;
    let floor = load_rows(conn)
        .await?
        .values()
        .map(|r| r.through)
        .fold(mark, i64::min);
    let run = crate::identity::new_id(conn).await?;
    sqlx::query("INSERT INTO memory_dream_runs(id,snapshot,floor,mark,status,started_at) VALUES(?,?,?,?,'running',?)")
        .bind(&run).bind(snapshot).bind(floor).bind(mark).bind(now()).execute(&mut *conn).await?;
    let run_at = Run {
        snapshot,
        floor,
        mark,
    };
    let (plans, vis) = prepare(conn, zone, &run_at).await?;
    let mut episodes = vec![];
    for p in &plans {
        let (offerable, pool) = (p.offerable(), p.pool(&vis));
        // The base finish holds the audience to; a row's own watermark, or the one its reads use.
        sqlx::query("INSERT INTO memory_dream_audiences(run,owner_kind,owner_id,base_revision,base_locked,base_through,offerable,pool,inputs) VALUES(?,?,?,?,?,?,?,?,?)")
            .bind(&run).bind(p.aud.kind()).bind(p.aud.id()).bind(p.revision()).bind(p.locked())
            .bind(p.row.as_ref().map_or(mark, |r| r.through)).bind(serde_json::to_string(&offerable)?).bind(serde_json::to_string(&pool)?)
            .bind(inputs(&vis, &pool)).execute(&mut *conn).await?;
        let needs = !offerable.is_empty() && !p.locked();
        episodes.push(json!({"owner":p.aud.label(),"locked":p.locked(),"offerable":offerable,"pool":if needs {pool} else {vec![]},"room":p.room(),"needs_selection":needs}));
    }
    Ok(
        json!({"run":run,"snapshot":snapshot,"episodes":episodes,"resident":resident_status(conn).await?}),
    )
}

/// What begin recorded for one audience.
struct Base {
    aud: Audience,
    revision: i64,
    locked: bool,
    offerable: Vec<i64>,
    pool: Vec<i64>,
    inputs: String,
}
impl Base {
    fn read(r: &sqlx::sqlite::SqliteRow) -> Result<Self> {
        Ok(Base {
            aud: Audience::parse(r.try_get("owner_kind")?, r.try_get("owner_id")?)?,
            revision: r.try_get("base_revision")?,
            locked: r.try_get("base_locked")?,
            offerable: serde_json::from_str(r.try_get("offerable")?)?,
            pool: serde_json::from_str(r.try_get("pool")?)?,
            inputs: r.try_get("inputs")?,
        })
    }
}
enum Staged {
    Write(Content),
    Unchanged,
    Empty,
    Deferred,
    Rejected(&'static str),
    Conflict(&'static str),
}

/// One batch of a run's audiences into its staging, those after `after` in key order: each is compared with
/// begin's base and, while it still matches, gets the row it would publish. No reader reads the staging.
async fn dream_stage(
    conn: &mut SqliteConnection,
    run: &str,
    claim: Option<&str>,
    after: &(String, String),
    outcome: &Outcome,
    all: bool,
    zone: &str,
) -> Result<Value> {
    let r = running(conn, run, claim).await?;
    let rows = sqlx::query("SELECT * FROM memory_dream_audiences WHERE run=? AND (owner_kind,owner_id)>(?,?) ORDER BY owner_kind,owner_id LIMIT ?")
        .bind(run).bind(&after.0).bind(&after.1).bind(BATCH as i64).fetch_all(&mut *conn).await?;
    // The next page starts after this one's last key, not at an offset: a row a forget removes from an
    // earlier page moves no later audience out of reach.
    let next = match rows.last() {
        Some(last) => {
            let key: (String, String) = (last.try_get("owner_kind")?, last.try_get("owner_id")?);
            let more: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM memory_dream_audiences WHERE run=? AND (owner_kind,owner_id)>(?,?))")
                .bind(run).bind(&key.0).bind(&key.1).fetch_one(&mut *conn).await?;
            more.then_some(key)
        }
        None => None,
    };
    let mut bases = vec![];
    for row in &rows {
        let base = Base::read(row)?;
        let named = outcome.episodes.get(&base.aud.label()).cloned();
        if !all && named.is_none() {
            continue;
        }
        let stored: Option<String> = row.try_get("selection")?;
        let is_named = named.is_some();
        let chosen: Option<Chosen> = match named {
            Some(s) => Some(s.into()),
            None => stored.map(|s| serde_json::from_str(&s)).transpose()?,
        };
        bases.push((base, chosen, is_named));
    }
    let mut done =
        json!({"next":next,"staged":0,"deferred":[],"rejected":[],"conflicts":[],"locked":[]});
    if bases.is_empty() {
        return Ok(done);
    }
    let (plans, vis) = prepare(conn, zone, &r).await?;
    let by: HashMap<&Audience, &Plan> = plans.iter().map(|p| (&p.aud, p)).collect();
    let at = now();
    let (mut staged, mut deferred, mut rejected, mut conflicts, mut locked) =
        (0, vec![], vec![], vec![], vec![]);
    for (base, chosen, named) in &bases {
        let label = base.aud.label();
        if *named && base.locked {
            locked.push(json!(label));
        }
        let result = stage_one(
            by.get(&base.aud).copied(),
            &vis,
            base,
            chosen.as_ref(),
            r.snapshot,
            &at,
        );
        let (state, code, c) = match result {
            Staged::Write(c) => ("staged", None, Some(c)),
            Staged::Unchanged => ("unchanged", None, None),
            Staged::Empty => ("empty", None, None),
            Staged::Deferred => ("deferred", None, None),
            Staged::Rejected(code) => ("rejected", Some(code), None),
            Staged::Conflict(code) => ("conflict", Some(code), None),
        };
        match state {
            "staged" | "unchanged" => staged += 1,
            "deferred" => deferred.push(json!(label)),
            "rejected" => rejected.push(json!({"owner":label,"code":code})),
            "conflict" => conflicts.push(json!({"owner":label,"code":code})),
            _ => {}
        }
        sqlx::query("UPDATE memory_dream_audiences SET selection=?,state=?,code=?,recent=?,memorable=?,months=? WHERE run=? AND owner_kind=? AND owner_id=?")
            .bind(chosen.as_ref().map(serde_json::to_string).transpose()?).bind(state).bind(code)
            .bind(c.as_ref().map(|c| serde_json::to_string(&c.recent)).transpose()?)
            .bind(c.as_ref().map(|c| serde_json::to_string(&c.memorable)).transpose()?)
            .bind(c.as_ref().map(|c| serde_json::to_string(&c.months)).transpose()?)
            .bind(run).bind(base.aud.kind()).bind(base.aud.id()).execute(&mut *conn).await?;
    }
    done["staged"] = json!(staged);
    done["deferred"] = json!(deferred);
    done["rejected"] = json!(rejected);
    done["conflicts"] = json!(conflicts);
    done["locked"] = json!(locked);
    Ok(done)
}

/// A digest of the pool as the comparator reads it (A1 episode_selection._candidate: title, content and
/// date, whitespace folded), so a retitle or a correction after begin shows. Staging keeps no text.
fn inputs(vis: &Visible, pool: &[i64]) -> String {
    let read: Vec<Value> = pool
        .iter()
        .map(|n| match vis.facts.get(n) {
            Some(f) => json!([
                n,
                f.day.to_string(),
                super::metadata::normalize(f.title.as_deref().unwrap_or("")),
                super::metadata::normalize(&f.body)
            ]),
            None => json!([n]),
        })
        .collect();
    format!("{:x}", Sha256::digest(Value::from(read).to_string()))
}

/// The audience's plan while it is still what begin recorded, else why not: a changed owner, lock, revision,
/// pool or anything the comparator reads of the pool means the caller compared something else.
fn unmoved<'a>(
    plan: Option<&'a Plan>,
    vis: &Visible,
    base: &Base,
) -> std::result::Result<&'a Plan, &'static str> {
    let plan = plan.ok_or("owner_gone")?;
    let pool = plan.pool(vis);
    if plan.locked() != base.locked {
        Err("lock_changed")
    } else if plan.revision() != base.revision {
        Err("revision_changed")
    } else if plan.offerable() != base.offerable
        || pool != base.pool
        || inputs(vis, &pool) != base.inputs
    {
        Err("pool_changed")
    } else {
        Ok(plan)
    }
}

/// One audience against its base: the row a run would publish, or why it publishes none. The row is kept
/// whole when the audience moved since begin.
fn stage_one(
    plan: Option<&Plan>,
    vis: &Visible,
    base: &Base,
    selection: Option<&Chosen>,
    snapshot: i64,
    at: &str,
) -> Staged {
    let plan = match unmoved(plan, vis, base) {
        Ok(plan) => plan,
        Err(code) => return Staged::Conflict(code),
    };
    let offerable = plan.offerable();
    let (mut memorable, mut recent) = (plan.memorable.clone(), plan.recent.clone());
    if plan.locked() {
        // The owner holds the impressions: no comparison; leavers are archived.
        recent = plan.window();
    } else if !offerable.is_empty() {
        let Some(selection) = selection else {
            return Staged::Deferred;
        };
        let offered = selection
            .offered
            .clone()
            .unwrap_or_else(|| offerable.clone());
        let pool: HashSet<i64> = plan.impressions().iter().chain(&offered).copied().collect();
        let code = if offered.is_empty() || !offerable.starts_with(&offered) {
            Some("offered_not_a_prefix")
        } else if selection.selected.len() > plan.room() {
            // The hidden impressions the row keeps take their places among the ten first.
            Some("too_many")
        } else if selection.selected.iter().collect::<HashSet<_>>().len()
            != selection.selected.len()
        {
            Some("duplicate_alias")
        } else if selection.selected.iter().any(|n| !pool.contains(n)) {
            Some("unknown_alias")
        } else if !selection.reasoned {
            Some("empty_reason")
        } else {
            None
        };
        if let Some(code) = code {
            return Staged::Rejected(code);
        }
        memorable = plan.held();
        for n in &selection.selected {
            let kept = plan.memorable.iter().find(|m| m.fact_id == *n).cloned();
            memorable.push(kept.unwrap_or(Memorable {
                fact_id: *n,
                since: at.into(),
                source: "dream".into(),
            }));
        }
        memorable.sort_by_key(|m| vis.facts.get(&m.fact_id).map(|f| f.key()));
        recent.retain(|n| !offered.contains(n));
    }
    let c = content(vis, &plan.aud, memorable, recent, snapshot, plan.locked());
    match &plan.row {
        Some(row)
            if row.recent == c.recent && row.memorable == c.memorable && row.months == c.months =>
        {
            Staged::Unchanged
        }
        None if c.recent.is_empty() && c.memorable.is_empty() => Staged::Empty,
        _ => Staged::Write(c),
    }
}

/// An owner a row may belong to: a current person root nobody forgot, or a group space an entry names.
async fn valid_owner(conn: &mut SqliteConnection, aud: &Audience) -> Result<bool> {
    let sql = match aud {
        Audience::Private(_) => {
            "SELECT EXISTS(SELECT 1 FROM persons p WHERE p.id=? AND p.current_root IS NULL AND NOT EXISTS(SELECT 1 FROM forgotten_people g WHERE g.person=p.id))"
        }
        Audience::Space(_) => {
            "SELECT EXISTS(SELECT 1 FROM entries WHERE scope='group' AND space=?)"
        }
    };
    Ok(sqlx::query_scalar(sql)
        .bind(aud.id())
        .fetch_one(&mut *conn)
        .await?)
}

/// Finish in one short transaction, under the finish's claim: refused while an audience is unstaged; then the
/// run's sets, then each staged audience whose owner, lock, revision and comparison inputs still equal
/// begin's, at the snapshot. Readers see all of it or, before this and after a failure, none of it. An
/// audience the run leaves alone keeps its own watermark.
async fn dream_publish(
    conn: &mut SqliteConnection,
    run: &str,
    claim: &str,
    status: &str,
    zone: &str,
) -> Result<Value> {
    let r = running(conn, run, Some(claim)).await?;
    let mut done = json!({"run":run,"status":status,"written":0,"unchanged":0,"deferred":[],"rejected":[],"conflicts":[],"resident":{"written":[],"rejected":[]}});
    if status != "failed" {
        // An audience no batch reached would be published past episodes nobody compared.
        let pending: Vec<String> = sqlx::query_scalar("SELECT owner_kind||':'||owner_id FROM memory_dream_audiences WHERE run=? AND state='pending' ORDER BY owner_kind,owner_id")
            .bind(run).fetch_all(&mut *conn).await?;
        if !pending.is_empty() {
            return Err(format!("audiences_pending: {}", pending.join(",")).into());
        }
        let (mut written, mut rejected) = (vec![], vec![]);
        let groups = candidates(conn).await?;
        for row in sqlx::query(
            "SELECT space,offered,fact_numbers FROM memory_dream_sets WHERE run=? ORDER BY space",
        )
        .bind(run)
        .fetch_all(&mut *conn)
        .await?
        {
            let space: String = row.try_get("space")?;
            let picked = Picked {
                offered: serde_json::from_str(row.try_get("offered")?)?,
                selected: serde_json::from_str(row.try_get("fact_numbers")?)?,
            };
            let owner = Some(space.clone());
            let list = groups.get(&space).map_or(&[][..], |l| l);
            match dream_set(conn, &space, &picked, r.snapshot, list).await {
                Ok(_) => written.push(json!(owner_label(&owner))),
                Err(e) => rejected.push(json!({"owner":owner_label(&owner),"code":e.to_string()})),
            }
        }
        done["resident"] = json!({"written":written,"rejected":rejected});
        // What each audience is now, against what begin recorded and the caller compared.
        let (plans, vis) = prepare(conn, zone, &r).await?;
        let by: HashMap<&Audience, &Plan> = plans.iter().map(|p| (&p.aud, p)).collect();
        let (mut written, mut unchanged) = (0, 0);
        let (mut deferred, mut rejected, mut conflicts) = (vec![], vec![], vec![]);
        for row in sqlx::query(
            "SELECT * FROM memory_dream_audiences WHERE run=? ORDER BY owner_kind,owner_id",
        )
        .bind(run)
        .fetch_all(&mut *conn)
        .await?
        {
            let base = Base::read(&row)?;
            let aud = &base.aud;
            let label = aud.label();
            let live = load_row(conn, aud).await?;
            let valid = valid_owner(conn, aud).await?;
            let mut state: String = row.try_get("state")?;
            let mut code: Option<String> = row.try_get("code")?;
            if matches!(state.as_str(), "staged" | "unchanged") {
                let changed = if valid {
                    unmoved(by.get(aud).copied(), &vis, &base).err()
                } else {
                    Some("owner_gone")
                };
                if let Some(c) = changed {
                    (state, code) = ("conflict".into(), Some(c.into()));
                }
            }
            match state.as_str() {
                "staged" => {
                    let c = Content {
                        recent: serde_json::from_str(row.try_get("recent")?)?,
                        memorable: serde_json::from_str(row.try_get("memorable")?)?,
                        months: serde_json::from_str(row.try_get("months")?)?,
                        through: r.snapshot,
                        locked: base.locked,
                    };
                    write_row(conn, aud, &c).await?;
                    written += 1;
                }
                "unchanged" => {
                    sqlx::query("UPDATE memory_episode_indexes SET through=? WHERE owner_kind=? AND owner_id=? AND through<?")
                        .bind(r.snapshot).bind(aud.kind()).bind(aud.id()).bind(r.snapshot).execute(&mut *conn).await?;
                    unchanged += 1;
                }
                "deferred" => deferred.push(json!(label)),
                "rejected" => rejected.push(json!({"owner":label,"code":code})),
                "conflict" => conflicts.push(json!({"owner":label,"code":code})),
                _ => {}
            }
            // Without a row, its reads would follow the run's snapshot past episodes nothing compared:
            // an empty row holds the watermark its reads used at begin.
            if matches!(state.as_str(), "deferred" | "rejected" | "conflict")
                && live.is_none()
                && valid
            {
                let at = now();
                sqlx::query("INSERT INTO memory_episode_indexes(owner_kind,owner_id,through,revision,created_at,updated_at) VALUES(?,?,?,1,?,?)")
                    .bind(aud.kind()).bind(aud.id()).bind(row.try_get::<i64, _>("base_through")?).bind(&at).bind(&at)
                    .execute(&mut *conn).await?;
            }
        }
        done["written"] = json!(written);
        done["unchanged"] = json!(unchanged);
        done["deferred"] = json!(deferred);
        done["rejected"] = json!(rejected);
        done["conflicts"] = json!(conflicts);
    }
    sqlx::query("DELETE FROM memory_dream_sets WHERE run=?")
        .bind(run)
        .execute(&mut *conn)
        .await?;
    sqlx::query("DELETE FROM memory_dream_audiences WHERE run=?")
        .bind(run)
        .execute(&mut *conn)
        .await?;
    sqlx::query(
        "UPDATE memory_dream_runs SET status=?,completed_at=? WHERE id=? AND status='running'",
    )
    .bind(status)
    .bind(now())
    .bind(run)
    .execute(&mut *conn)
    .await?;
    Ok(done)
}

async fn set_memorable(
    conn: &mut SqliteConnection,
    entry: &str,
    facts: &[i64],
    zone: &str,
) -> Result<Value> {
    let aud = audience(conn, entry).await?;
    if !valid_owner(conn, &aud).await? {
        return Err(format!("owner_invalid: {}", aud.label()).into());
    }
    let vis = visible(conn, zone).await?;
    if let Some((code, ids)) = check_memorable(&vis, &aud, facts) {
        return Err(format!("{code}: {ids:?}").into());
    }
    let row = load_row(conn, &aud).await?;
    let at = now();
    let mut memorable: Vec<Memorable> = facts
        .iter()
        .map(|n| Memorable {
            fact_id: *n,
            since: row
                .iter()
                .flat_map(|r| &r.memorable)
                .find(|m| m.fact_id == *n)
                .map_or(at.clone(), |m| m.since.clone()),
            source: "owner".into(),
        })
        .collect();
    memorable.sort_by_key(|m| vis.facts.get(&m.fact_id).map(|f| f.key()));
    let shown = vis.by.get(&aud).cloned().unwrap_or_default();
    let base = row.as_ref().map_or_else(
        || shown[shown.len().saturating_sub(RECENT)..].to_vec(),
        |r| r.recent.clone(),
    );
    let recent = base.into_iter().filter(|n| !facts.contains(n)).collect();
    let through = match &row {
        Some(r) => r.through,
        None => max_number(conn).await?,
    };
    let revision = write_row(
        conn,
        &aud,
        &content(&vis, &aud, memorable, recent, through, true),
    )
    .await?;
    Ok(json!({"owner":aud.label(),"memorable":facts,"revision":revision}))
}

fn check_memorable(
    vis: &Visible,
    aud: &Audience,
    facts: &[i64],
) -> Option<(&'static str, Vec<i64>)> {
    if facts.len() > MEMORABLE {
        return Some(("too_many", vec![]));
    }
    if facts.iter().collect::<HashSet<_>>().len() != facts.len() {
        return Some(("duplicate_fact", vec![]));
    }
    let shown = vis.by.get(aud).cloned().unwrap_or_default();
    let missing: Vec<i64> = facts
        .iter()
        .copied()
        .filter(|n| !shown.contains(n))
        .collect();
    (!missing.is_empty()).then_some(("unavailable_fact", missing))
}

/// The current form of every impression a row keeps.
async fn impressions(
    conn: &mut SqliteConnection,
    zone: &str,
    rows: &BTreeMap<Audience, IndexRow>,
    vis: &mut Visible,
) -> Result<HashMap<i64, (i64, bool)>> {
    let listed: Vec<i64> = rows
        .values()
        .flat_map(|r| r.memorable.iter().map(|m| m.fact_id))
        .collect();
    current(conn, zone, &listed, &mut vis.facts).await
}

/// What the core generates for one audience at `through`: the last 15 episodes shown up to it, the
/// older ones as the pool, and the row's impressions still shown. A plan may change only its selection.
fn plan_for(
    vis: &Visible,
    row: Option<&IndexRow>,
    current: &HashMap<i64, (i64, bool)>,
    aud: &Audience,
    through: i64,
) -> (Vec<i64>, Vec<i64>, Vec<i64>) {
    let shown: Vec<i64> = vis
        .by
        .get(aud)
        .into_iter()
        .flatten()
        .copied()
        .filter(|n| *n <= through)
        .collect();
    let recent = shown[shown.len().saturating_sub(RECENT)..].to_vec();
    let mut generated: Vec<i64> = vec![];
    for m in row.iter().flat_map(|r| &r.memorable) {
        if let Some(&(c, _)) = current.get(&m.fact_id)
            && shown.contains(&c)
            && !generated.contains(&c)
        {
            generated.push(c);
        }
    }
    generated.truncate(MEMORABLE);
    let pool = shown
        .iter()
        .copied()
        .filter(|n| !recent.contains(n))
        .collect();
    (recent, pool, generated)
}

async fn generate(conn: &mut SqliteConnection, entry: Option<&str>, zone: &str) -> Result<Value> {
    let rows = load_rows(conn).await?;
    let mut vis = visible(conn, zone).await?;
    let through = max_number(conn).await?;
    let mut owners = vec![];
    match entry {
        Some(entry) => {
            let aud = audience(conn, entry).await?;
            if !valid_owner(conn, &aud).await? {
                return Err(format!("owner_invalid: {}", aud.label()).into());
            }
            owners.push(aud);
        }
        None => {
            for aud in vis.by.keys().cloned().collect::<Vec<_>>() {
                if valid_owner(conn, &aud).await? {
                    owners.push(aud);
                }
            }
        }
    }
    let current = impressions(conn, zone, &rows, &mut vis).await?;
    let mut plans = vec![];
    for aud in owners {
        let row = rows.get(&aud);
        let (recent, pool, generated) = plan_for(&vis, row, &current, &aud, through);
        plans.push(Planned {
            owner: aud.label(),
            base_revision: row.map_or(0, |r| r.revision),
            base_locked: row.is_some_and(|r| r.locked),
            through,
            recent,
            pool,
            memorable: generated.clone(),
            generated,
        });
    }
    Ok(serde_json::to_value(Plans { plans })?)
}

async fn apply_plans(conn: &mut SqliteConnection, plans: &[Planned], zone: &str) -> Result<Value> {
    let rows = load_rows(conn).await?;
    let mut vis = visible(conn, zone).await?;
    let current = impressions(conn, zone, &rows, &mut vis).await?;
    let top = max_number(conn).await?;
    let (mut applied, mut rejected) = (vec![], vec![]);
    let at = now();
    for plan in plans {
        let reject =
            |code: &str, ids: Vec<i64>| json!({"owner":plan.owner,"code":code,"fact_ids":ids});
        let aud = match plan
            .owner
            .split_once(':')
            .map(|(k, i)| Audience::parse(k, i))
        {
            Some(Ok(aud)) if valid_owner(conn, &aud).await? => aud,
            _ => {
                rejected.push(reject("owner_invalid", vec![]));
                continue;
            }
        };
        let row = load_row(conn, &aud).await?;
        // A plan holds for the snapshot it was generated at, which is the one the core generates now: a plan
        // moved to an older one could rewrite a row at a newer watermark with what that snapshot showed.
        let code = if plan.through > top {
            Some(("through_ahead", vec![]))
        } else if plan.through < top {
            Some(("snapshot_moved", vec![]))
        } else if row.as_ref().is_some_and(|r| r.locked) != plan.base_locked {
            Some(("lock_changed", vec![]))
        } else if row.as_ref().map_or(0, |r| r.revision) != plan.base_revision {
            Some(("revision_changed", vec![]))
        } else if plan.base_locked {
            // A locked row takes only the owner's own `set`, never a generated plan.
            Some(("locked", vec![]))
        } else if plan_for(&vis, row.as_ref(), &current, &aud, plan.through)
            != (
                plan.recent.clone(),
                plan.pool.clone(),
                plan.generated.clone(),
            )
        {
            Some(("plan_changed", vec![]))
        } else {
            check_memorable(&vis, &aud, &plan.memorable)
        };
        if let Some((code, ids)) = code {
            rejected.push(reject(code, ids));
            continue;
        }
        let edited = plan.memorable != plan.generated;
        // An impression the row keeps keeps its source and since; the rest are the owner's additions.
        let mut memorable: Vec<Memorable> = plan
            .memorable
            .iter()
            .map(|n| {
                row.iter()
                    .flat_map(|r| &r.memorable)
                    .find(|m| current.get(&m.fact_id).map_or(m.fact_id, |c| c.0) == *n)
                    .map_or_else(
                        || Memorable {
                            fact_id: *n,
                            since: at.clone(),
                            source: "owner".into(),
                        },
                        |m| Memorable {
                            fact_id: *n,
                            ..m.clone()
                        },
                    )
            })
            .collect();
        memorable.sort_by_key(|m| vis.facts.get(&m.fact_id).map(|f| f.key()));
        let recent = plan
            .recent
            .iter()
            .copied()
            .filter(|n| !plan.memorable.contains(n))
            .collect();
        let revision = write_row(
            conn,
            &aud,
            &content(&vis, &aud, memorable, recent, plan.through, edited),
        )
        .await?;
        applied
            .push(json!({"owner":plan.owner,"revision":revision,"edited":edited,"locked":edited}));
    }
    Ok(json!({"applied":applied,"rejected":rejected}))
}
