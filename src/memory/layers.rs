//! Layered memory P1 and P2.1 (upstream 0162, 0163, 0165; #685, #687, #689, #699, #739).
//!
//! Two derived views of the facts, both keyed by fact number and both rebuildable from them:
//! the resident core sets (a group's, and SELF's principles) and one episode index row per
//! audience (a private chat's person root, or a group). Every row changes only through this
//! module's `apply`, inside the single writer's transaction; each change compares the owner,
//! revision and lock it was planned against. Rendering reads, never writes, and shows what the last
//! finished Dream published (0085, upstream 0181): the list, row and title as they stood then, of facts
//! unchanged since. It re-checks every listed fact, so one that is forgotten, superseded, contested or whose
//! evidence no longer fits the audience leaves the prompt at the next turn; what replaces it waits for a Dream.
use crate::{Result, store::Store};
use chrono::{DateTime, NaiveDate, SecondsFormat, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use sqlx::{Row, SqliteConnection};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

const MAX_SET: usize = 10;
const MAX_EXPLICIT: usize = 30;
const RECENT: usize = 15;
const MEMORABLE: usize = 10;
/// Plans one write transaction applies; a plan over many audiences takes several.
const BATCH: usize = 16;
pub(super) const DEFAULT_ZONE: &str = "Asia/Shanghai";
const HEADER: &str = "常驻记忆（少量稳定条目；其余记忆用 search_memory 查，可按 fact 编号读取。条目之间冲突时以编号大的为准，并说明存在冲突）";
const UNTITLED: &str = "（未命名经历）";
/// Explicit memory: an explicit attribution, or a fact the person's own `/ai memory add` created
/// (upstream's explicit source). Read from the rows, so facts written before this reader count too.
const EXPLICIT: &str = "(a.authority='explicit' OR f.created_execution IN(SELECT execution FROM memory_command_events))";
/// Whether it was explicit at its first change since the last publication; NULL without one.
const EXPLICIT_THEN: &str = "(SELECT e.was_explicit FROM memory_fact_state_events e WHERE e.fact=f.id
            AND e.id>(SELECT max(published_state_event_id) FROM memory_dream_runs) ORDER BY e.id LIMIT 1)";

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
    /// The episode index this entry's next turn renders.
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
    /// Read the lexical fallback graph of the caller's current partitions.
    Neighbors { execution: String, actor: String },
    /// Start a run at the current fact snapshot; records each audience's and each due group's base and returns
    /// the pools, rooms and candidates.
    Begin,
    /// Record choices for a running run in one transaction, published by nothing until finish:
    /// {"episodes": {label: {"offered"?, "selected", "reason"}}, "resident": {space: {"offered", "selected"}}}.
    Stage { run: String, outcome: String },
    /// Finish a run in one transaction: {"status", "episodes", "resident"}; records the choices it names, then
    /// publishes the rows derived from the facts as they are then.
    Finish { run: String, outcome: String },
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Selection {
    #[serde(default)]
    offered: Option<Vec<i64>>,
    selected: Vec<i64>,
    reason: String,
}
/// What a run records of a selection: the offered prefix, the choice and whether a reason was given. Never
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
    /// P4 profiles, each checked and committed on its own as the call records it.
    #[serde(default)]
    profiles: Vec<super::profiles::Proposal>,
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
    /// Upstream's plan file has neither the lock state nor the pool: such a plan carries a model's own
    /// choice, so it is held to its revision and to what its audience sees now, not to the core's own plan.
    #[serde(default)]
    base_locked: Option<bool>,
    through: i64,
    recent: Vec<i64>,
    #[serde(default)]
    pool: Option<Vec<i64>>,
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
    /// One call's choices for a running run: recorded whole or refused whole.
    DreamStage {
        run: String,
        outcome: Box<Outcome>,
    },
    /// Record the call's choices, derive and publish every row, and end the run, in one transaction.
    DreamFinish {
        run: String,
        outcome: Box<Outcome>,
        zone: String,
    },
}

pub(super) fn now() -> String {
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
            // The facts the group asked to have remembered; a set may name none of them.
            let explicit: Vec<i64> = sqlx::query_scalar(&format!(
                "SELECT f.number FROM memory_facts f LEFT JOIN memory_attributions a ON a.fact=f.id
                 WHERE f.status='active' AND f.kind='group' AND f.space=? AND {EXPLICIT} ORDER BY f.number"
            ))
            .bind(&owner)
            .fetch_all(&mut *tx)
            .await?;
            Ok(
                json!({"owner":owner_label(&owner),"explicit":explicit,"core_set":load_set(&mut tx, &owner).await?}),
            )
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
            let due = due(&mut tx).await?;
            resident_status(&mut tx, &due).await
        }
    }
}

/// Every conversation there is, closed ones too, and the watermark of the last finished Dream run.
pub async fn conversations(store: &Store) -> Result<Value> {
    let mut tx = store.readers().begin().await?;
    let through = watermark(&mut tx).await?;
    let rows: Vec<(String, String, Option<String>, Option<String>)> = sqlx::query_as(
        "SELECT n.id,n.scope,coalesce(p.current_root,p.id),n.space FROM entries n
         LEFT JOIN assignments s ON s.id=n.actor_stage LEFT JOIN persons p ON p.id=s.original_person ORDER BY n.id",
    )
    .fetch_all(&mut *tx)
    .await?;
    Ok(
        json!({"through":through,"conversations":rows.iter().map(|(id,scope,person,space)|json!({
        "id":id,"kind":if scope=="private" {"private"} else {"space"},"person":person,"space":space})).collect::<Vec<_>>()}),
    )
}

/// The text and title of each listed fact that exists, by its number.
pub async fn fact_content(store: &Store, facts: &str) -> Result<Value> {
    let mut tx = store.readers().begin().await?;
    let found = load(&mut tx, DEFAULT_ZONE, Scope::Numbers(numbers(facts)?)).await?;
    Ok(
        json!({"facts":found.values().map(|f|(f.number.to_string(),json!({"text":f.body,"title":f.title})))
        .collect::<BTreeMap<_, _>>()}),
    )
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
        Dream::Neighbors { execution, actor } => {
            super::retrieve::text_groups(store, &execution, &actor).await
        }
        Dream::Begin => store.write(change(Change::DreamBegin { zone })).await,
        Dream::Stage { run, outcome } => {
            let outcome: Outcome = serde_json::from_str(&outcome)?;
            if outcome.status.is_some() {
                return Err("a stage step has no status; finish names it".into());
            }
            let outcome = Box::new(outcome);
            store
                .write(change(Change::DreamStage { run, outcome }))
                .await
        }
        Dream::Finish { run, outcome } => {
            let outcome: Outcome = serde_json::from_str(&outcome)?;
            let status = outcome.status.clone().unwrap_or_default();
            if !matches!(status.as_str(), "completed" | "partial_failed" | "failed") {
                return Err("a run finishes completed, partial_failed or failed".into());
            }
            let outcome = Box::new(outcome);
            store
                .write(change(Change::DreamFinish { run, outcome, zone }))
                .await
        }
    }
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
            // Handing the set back is an owner change: a run that began before it no longer applies.
            let done = sqlx::query("UPDATE memory_resident_sets SET source='dream',revision=revision+1,updated_at=? WHERE owner_kind='space' AND owner_space=? AND source='owner'")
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
            let done = sqlx::query("UPDATE memory_facts SET prompt_before_title=coalesce(prompt_before_title,title,''),title=? WHERE number=? AND status='active' AND id IN(SELECT fact FROM extract_fact_details WHERE kind='episode')")
                .bind(&title).bind(fact).execute(&mut *conn).await?;
            if done.rows_affected() != 1 {
                return Err(format!("fact {fact} is no active episode").into());
            }
            Ok(json!({"fact_id":fact,"title":title}))
        }
        Change::DreamBegin { zone } => dream_begin(conn, zone).await,
        Change::DreamStage { run, outcome } => {
            running(conn, run).await?;
            let mut done = record(conn, run, outcome).await?;
            done["run"] = json!(run);
            Ok(done)
        }
        Change::DreamFinish { run, outcome, zone } => dream_finish(conn, run, outcome, zone).await,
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

/// The version of a fact's text, of `f` at `v`: the first revision that said what it says now. What only changes around
/// the text, or puts it back, leaves it as it was.
pub(super) const WORDING: &str = "coalesce((SELECT min(w.revision) FROM memory_versions w WHERE w.fact=f.id AND w.body=v.body),f.revision)";

/// One fact as the layers judge it; every condition comes back as a column.
#[derive(Clone)]
pub(super) struct Fact {
    number: i64,
    pub(super) wording: i64,
    pub(super) scope: String,
    body: String,
    title: Option<String>,
    /// The title the last publication shows; empty for one that had none then.
    prompt_title: Option<String>,
    day: NaiveDate,
    active: bool,
    /// A Dream has published and the fact's state has not changed since.
    pub(super) published: bool,
    /// Keeps the place the last publication gave it among the explicit facts although it is no longer shown: it
    /// was active and undisputed then, and was not erased.
    held: bool,
    pub(super) explicit: bool,
    /// Explicit when the last publication gave out the places. A correction since may have changed the basis.
    explicit_then: bool,
    /// Episode, active, unexpired, not a third party's: what an index row may keep listing.
    listable: bool,
    /// Listable and shown now: conflict clear and the subject enabled. Hiding is reversible.
    eligible: bool,
    /// Resident conditions: active, clear, unexpired, a fact or preference, a person fact not a third party's.
    pub(super) resident: bool,
    /// The person the fact was written about, as written; a merge moves only `subject_root`.
    pub(super) subject: Option<String>,
    pub(super) subject_root: Option<String>,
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

pub(super) enum Scope {
    Numbers(Vec<i64>),
    /// Active person facts whose subject's root is listed.
    Persons(Vec<String>),
    Explicit(String),
    Episodes,
    Candidates,
}

pub(super) async fn load(
    conn: &mut SqliteConnection,
    zone: &str,
    scope: Scope,
) -> Result<HashMap<i64, Fact>> {
    let (filter, list): (String, String) = match &scope {
        Scope::Numbers(n) => (
            "f.number IN(SELECT value FROM json_each(?))".into(),
            serde_json::to_string(n)?,
        ),
        Scope::Persons(roots) => (
            "f.status='active' AND f.kind='person' AND coalesce(p.current_root,p.id) IN(SELECT value FROM json_each(?))".into(),
            serde_json::to_string(roots)?,
        ),
        Scope::Explicit(root) => (
            format!("f.person IN(SELECT id FROM persons WHERE coalesce(current_root,id)=?) AND ({EXPLICIT} OR {EXPLICIT_THEN})"),
            root.clone(),
        ),
        Scope::Episodes => (
            "f.status='active' AND d.kind='episode' AND ?=?".into(),
            String::new(),
        ),
        Scope::Candidates => (
            "f.status='active' AND f.kind='group' AND coalesce(d.kind,'fact') IN('fact','preference') AND ?=?".into(),
            String::new(),
        ),
    };
    let sql = format!(
        "SELECT f.number,{WORDING} AS wording,f.kind AS scope,f.status,f.title,coalesce(f.prompt_before_title,f.title) AS prompt_title,f.space,f.visibility,coalesce(v.body,'') AS body,coalesce(d.kind,'fact') AS mkind,
          strftime('%Y-%m-%dT%H:%M:%SZ',coalesce(d.valid_from,(SELECT created_at FROM memory_versions WHERE fact=f.id AND revision=1))) AS at,
          (SELECT max(published_state_event_id) FROM memory_dream_runs) IS NOT NULL AS dreamed,
          (SELECT e.was_active FROM memory_fact_state_events e WHERE e.fact=f.id
            AND e.id>(SELECT max(published_state_event_id) FROM memory_dream_runs) ORDER BY e.id LIMIT 1) AS changed,
          coalesce(d.valid_until IS NULL OR julianday(d.valid_until)>(SELECT max(julianday(published_at)) FROM memory_dream_runs),0) AS unexpired_then,
          (d.valid_until IS NULL OR julianday(d.valid_until)>julianday('now')) AS unexpired,a.authority,{EXPLICIT} AS explicit,coalesce({EXPLICIT_THEN},{EXPLICIT}) AS explicit_then,
          NOT EXISTS(SELECT 1 FROM memory_conflict_flags c WHERE c.fact=f.id AND ((c.role='original' AND f.status='active') OR (c.role='alternative' AND f.status='retracted'))) AS clear,
          (f.person IS NULL OR (p.enabled AND r.enabled)) AS enabled,f.person AS subject,coalesce(p.current_root,p.id) AS subject_root,
          vn.space AS visible_space,coalesce(vp.current_root,vp.id) AS visible_root
         FROM memory_facts f JOIN memory_versions v ON v.fact=f.id AND v.revision=f.revision
         LEFT JOIN extract_fact_details d ON d.fact=f.id LEFT JOIN memory_attributions a ON a.fact=f.id
         LEFT JOIN persons p ON p.id=f.person LEFT JOIN persons r ON r.id=coalesce(p.current_root,p.id)
         LEFT JOIN entries vn ON vn.id=f.visibility_entry LEFT JOIN assignments vs ON vs.id=vn.actor_stage LEFT JOIN persons vp ON vp.id=vs.original_person
         WHERE {filter}"
    );
    let mut query = sqlx::query(&sql).bind(&list);
    if matches!(scope, Scope::Episodes | Scope::Candidates) {
        query = query.bind(String::new());
    }
    let tz = zone
        .parse::<chrono_tz::Tz>()
        .map_err(|e| format!("time zone {zone}: {e}"))?;
    let mine = crate::settings::get().reflection.self_memory;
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
        // With Yuki's own memory switched off none of it is shown anywhere; what holds it keeps it for later.
        let on = mine || scope != "self";
        let lasting =
            matches!(mkind.as_str(), "fact" | "preference") && (!person || (not_third && enabled));
        let dreamed: bool = row.try_get("dreamed")?;
        // The first change since the last publication, by whether the fact was active and undisputed before it.
        let changed: Option<bool> = row.try_get("changed")?;
        let fact = Fact {
            number: row.try_get("number")?,
            wording: row.try_get("wording")?,
            body: row.try_get("body")?,
            title: row.try_get("title")?,
            prompt_title: row.try_get("prompt_title")?,
            day,
            active,
            published: dreamed && changed.is_none(),
            held: dreamed
                && lasting
                && row.try_get::<bool, _>("unexpired_then")?
                && row.try_get::<String, _>("status")? != "erased"
                && changed.unwrap_or(active && clear && !unexpired),
            explicit: row.try_get("explicit")?,
            explicit_then: row.try_get("explicit_then")?,
            listable,
            eligible: listable && clear && enabled && on,
            resident: active && clear && unexpired && lasting && on,
            subject: row.try_get("subject")?,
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
pub(super) struct Origin {
    pub(super) direct: bool,
    pub(super) private: bool,
    /// It came along with a memory an administrator joined to this one: it says nothing of where this one's words were
    /// said.
    pub(super) joined: bool,
    pub(super) root: Option<String>,
    /// The conversation's counterpart and the row's author as recorded when the row was written, never
    /// moved by a merge (the author is absent only for a tool receipt).
    pub(super) person: Option<String>,
    pub(super) author: Option<String>,
    pub(super) space: Option<String>,
}
pub(super) async fn origins(
    conn: &mut SqliteConnection,
    numbers: impl IntoIterator<Item = i64>,
) -> Result<HashMap<i64, Vec<Origin>>> {
    let wanted: Vec<i64> = numbers.into_iter().collect();
    let mut found: HashMap<i64, Vec<Origin>> = HashMap::new();
    if wanted.is_empty() {
        return Ok(found);
    }
    let rows = sqlx::query("SELECT f.number,e.kind='event' AS direct,n.scope='private' AS private,coalesce(p.current_root,p.id) AS root,s.original_person AS person,e.author,n.space,
         EXISTS(WITH RECURSIVE family(id) AS(SELECT f.id UNION SELECT q.source FROM family JOIN memory_equivalences q ON q.target=family.id)
          SELECT 1 FROM family JOIN memory_equivalences q ON q.target=family.id JOIN memory_evidence s ON s.fact=q.source
          WHERE q.operation LIKE 'memory-merge:%' AND s.kind=e.kind AND s.source_key=e.source_key AND s.source_version=e.source_version AND s.quote IS e.quote) AS joined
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
                joined: row.try_get("joined")?,
                root: row.try_get("root")?,
                person: row.try_get("person")?,
                author: row.try_get("author")?,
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
pub(super) async fn current(
    conn: &mut SqliteConnection,
    zone: &str,
    listed: &[i64],
    facts: &mut HashMap<i64, Fact>,
) -> Result<HashMap<i64, (i64, bool)>> {
    Ok(chains(conn, zone, listed, facts, false)
        .await?
        .into_iter()
        .map(|(n, (to, same, _))| (n, (to, same)))
        .collect())
}
/// As `current`, with the numbers each chain passed on the way: the listed one first, the active one it
/// ended at left out, so an active listed number walked nothing. For a prompt (`published`) a fact changed since
/// the last publication is absent at every step: a merge into an old fact waits for the Dream like a new one.
pub(super) async fn chains(
    conn: &mut SqliteConnection,
    zone: &str,
    listed: &[i64],
    facts: &mut HashMap<i64, Fact>,
    published: bool,
) -> Result<HashMap<i64, (i64, bool, Vec<i64>)>> {
    let missing: Vec<i64> = listed
        .iter()
        .copied()
        .filter(|n| !facts.contains_key(n))
        .collect();
    if !missing.is_empty() {
        facts.extend(load(conn, zone, Scope::Numbers(missing)).await?);
    }
    let mut resolved = HashMap::new();
    let mut frontier: HashMap<i64, (i64, bool, Vec<i64>)> = HashMap::new();
    let waits = |f: Option<&Fact>| published && f.is_none_or(|f| !f.published);
    for &n in listed {
        if waits(facts.get(&n)) {
            continue;
        }
        if facts.get(&n).is_some_and(|f| f.active) {
            resolved.insert(n, (n, true, vec![]));
        } else {
            frontier.insert(n, (n, true, vec![n]));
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
            if walked.contains(&following) || waits(facts.get(&following)) {
                continue;
            }
            if facts.get(&following).is_some_and(|f| f.active) {
                resolved.insert(origin, (following, same && rewrite, walked));
            } else {
                walked.push(following);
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

/// A core set as its owner and Dream read it, and as the last publication shows it.
async fn stored_set(
    conn: &mut SqliteConnection,
    owner: &Option<String>,
) -> Result<Option<(Value, Vec<i64>)>> {
    let row = sqlx::query("SELECT fact_numbers,coalesce(prompt_before,fact_numbers) AS prompt,source,considered_through,revision,selected_at FROM memory_resident_sets WHERE owner_kind=? AND coalesce(owner_space,'')=?")
        .bind(if owner.is_some() { "space" } else { "self" }).bind(owner.clone().unwrap_or_default())
        .fetch_optional(&mut *conn).await?;
    row.map(|r| {
        Ok((
            json!({"fact_ids":serde_json::from_str::<Value>(r.try_get("fact_numbers")?)?,"source":r.try_get::<String,_>("source")?,
            "considered_through":r.try_get::<i64,_>("considered_through")?,"revision":r.try_get::<i64,_>("revision")?,"selected_at":r.try_get::<Option<String>,_>("selected_at")?}),
            serde_json::from_str(r.try_get("prompt")?)?,
        ))
    })
    .transpose()
}
async fn load_set(conn: &mut SqliteConnection, owner: &Option<String>) -> Result<Value> {
    Ok(stored_set(conn, owner)
        .await?
        .map_or(Value::Null, |(set, _)| set))
}
async fn published_set(conn: &mut SqliteConnection, owner: &Option<String>) -> Result<Vec<i64>> {
    Ok(stored_set(conn, owner)
        .await?
        .map(|(_, prompt)| prompt)
        .unwrap_or_default())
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
            let held: String = r.try_get("source")?;
            if source == "dream" && held == "owner" {
                return Err("resident_set_locked_by_owner".into());
            }
            // The list or its holder: an owner taking the set over is a change even with the same list.
            let relisted = serde_json::from_str::<Vec<i64>>(r.try_get("fact_numbers")?)? != wanted;
            let changed = held != source || relisted;
            sqlx::query("UPDATE memory_resident_sets SET prompt_before=CASE WHEN ? THEN coalesce(prompt_before,fact_numbers) ELSE prompt_before END,fact_numbers=?,source=?,revision=revision+?,considered_through=coalesce(?,considered_through),selected_at=?,updated_at=? WHERE owner_kind=? AND coalesce(owner_space,'')=?")
                .bind(relisted).bind(&list).bind(source).bind(i64::from(changed)).bind(through).bind(&at).bind(&at).bind(kind).bind(&space).execute(&mut *conn).await?;
        }
        None => {
            sqlx::query("INSERT INTO memory_resident_sets(owner_kind,owner_space,fact_numbers,prompt_before,source,considered_through,revision,selected_at,created_at,updated_at) VALUES(?,?,?,'[]',?,?,1,?,?,?)")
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
        lists.push(("[本群]", published_set(conn, &Some(space.clone())).await?));
    }
    let principles = published_set(conn, &None).await?;
    if let Audience::Private(root) = aud {
        let found = load(conn, DEFAULT_ZONE, Scope::Explicit(root.clone())).await?;
        explicit = found
            .values()
            .filter(|f| f.explicit_then && ((f.resident && f.published) || f.held))
            .map(|f| f.number)
            .collect();
        explicit.sort();
        facts.extend(found);
    }
    lists.push(("[我自己的原则]", principles));
    let all: Vec<i64> = lists.iter().flat_map(|(_, l)| l.iter().copied()).collect();
    let current = chains(conn, DEFAULT_ZONE, &all, &mut facts, true).await?;
    let wanted: Vec<i64> = current
        .values()
        .map(|(n, _, _)| *n)
        .chain(explicit.iter().copied())
        .collect();
    let evidence = origins(conn, wanted).await?;
    let fits = |f: &Fact| evidence_fits(aud, evidence.get(&f.number).map_or(&[][..], |e| e));
    let mut sections: Vec<(&str, Vec<i64>, usize, String)> = vec![];
    let mut omitted = 0;
    if matches!(aud, Audience::Private(_)) {
        // A fact withdrawn since the publication leaves its place empty: the overflow moves up at the next Dream.
        let places: Vec<i64> = explicit
            .iter()
            .copied()
            .filter(|n| fits(&facts[n]))
            .collect();
        let (first, rest) = places.split_at(places.len().min(MAX_EXPLICIT));
        let live = |n: &&i64| facts[*n].resident && facts[*n].published;
        let shown: Vec<i64> = first.iter().filter(live).copied().collect();
        omitted = rest.iter().filter(live).count();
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
            .filter_map(|n| current.get(n).map(|(c, _, _)| *c))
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
    // P4 profiles sit before the principles: a private chat's person, or the group's listed members. They
    // degrade on their own, like the index.
    let profiles = match aud {
        Audience::Private(root) => super::profiles::private_lines(conn, root).await,
        Audience::Space(space) => super::profiles::group_lines(conn, space).await,
    };
    let mut profiles = profiles.unwrap_or_else(|e| {
        eprintln!(
            "memory_profile_render_failed: {}",
            super::profiles::failure(e.as_ref())
        );
        super::profiles::Rendered::default()
    });
    let (mut seen, mut lines, mut rendered) = (HashSet::new(), vec![], vec![]);
    for (title, candidates, cap, note) in sections {
        if title == "[我自己的原则]" {
            lines.append(&mut profiles.lines);
            rendered.append(&mut profiles.fact_ids);
        }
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

/// A group's set against its candidates (A1 ResidentQueue.review): the set's revision, the considered
/// watermark, the listed facts still candidates, and the candidates above the watermark not listed, in number
/// order.
struct Review {
    held: bool,
    revision: i64,
    through: i64,
    listed: Vec<i64>,
    kept: Vec<i64>,
    unseen: Vec<i64>,
}
/// The facts an import brought that stand as they came: whoever kept them before has judged them.
async fn brought(conn: &mut SqliteConnection) -> Result<HashSet<i64>> {
    Ok(sqlx::query_scalar::<_, i64>(
        "SELECT f.number FROM memory_upkeep_brought b JOIN memory_facts f ON f.id=b.fact AND f.revision=b.revision",
    )
    .fetch_all(conn)
    .await?
    .into_iter()
    .collect())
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
    let judged: HashSet<i64> = sqlx::query_scalar::<_, i64>(
        "SELECT f.number FROM memory_upkeep_brought b JOIN memory_facts f ON f.id=b.fact AND f.revision=b.revision WHERE f.space=?",
    )
    .bind(space)
    .fetch_all(&mut *conn)
    .await?
    .into_iter()
    .collect();
    let unseen = candidates
        .iter()
        .copied()
        .filter(|n| *n > through && !kept.contains(n) && !judged.contains(n))
        .collect();
    Ok(Review {
        held: set["source"] == "owner",
        revision: set["revision"].as_i64().unwrap_or(0),
        through,
        listed,
        kept,
        unseen,
    })
}

/// A due group as begin recorded it: the set's revision, its kept facts and its unseen candidates, all at or
/// below the snapshot.
struct SetBase {
    revision: i64,
    kept: Vec<i64>,
    unseen: Vec<i64>,
}

/// A Dream choice for one group (A1 ResidentSelection.select L446-464), held to begin's base: an owner change
/// since begin refuses it. Nothing offered keeps the kept facts the core still finds candidates. Otherwise the
/// offered prefix of begin's unseen candidates and a set from begin's kept facts and that prefix; the considered
/// watermark moves through the last offered candidate only, so one the comparison never saw stays pending.
async fn dream_set(
    conn: &mut SqliteConnection,
    space: &str,
    base: &SetBase,
    picked: &Picked,
    candidates: &[i64],
) -> Result<Value> {
    let r = review(conn, space, candidates).await?;
    if r.held {
        return Err("resident_set_locked_by_owner".into());
    }
    if r.revision != base.revision {
        return Err("owner_changed".into());
    }
    let (selected, through) = match picked.offered.last() {
        None => (r.kept, r.through),
        Some(last) => {
            if !base.unseen.starts_with(&picked.offered) {
                return Err(format!(
                    "offered_not_a_prefix: {:?} of {:?}",
                    picked.offered, base.unseen
                )
                .into());
            }
            if let Some(n) = picked
                .selected
                .iter()
                .find(|n| !base.kept.contains(n) && !picked.offered.contains(n))
            {
                return Err(format!("not_offered: {n}").into());
            }
            (picked.selected.clone(), r.through.max(*last))
        }
    };
    write_set(conn, &Some(space.into()), &selected, "dream", Some(through)).await
}

/// Groups due for the Dream selection, each with its review: unlocked, with an unseen candidate or a listed
/// entry no longer a candidate (cleanup).
async fn due(conn: &mut SqliteConnection) -> Result<Vec<(String, Review)>> {
    let mut by_space = candidates(conn).await?;
    for space in sqlx::query_scalar::<_, String>(
        "SELECT owner_space FROM memory_resident_sets WHERE owner_kind='space' AND source='dream'",
    )
    .fetch_all(&mut *conn)
    .await?
    {
        by_space.entry(space).or_default();
    }
    let mut due = vec![];
    for (space, list) in &by_space {
        let r = review(conn, space, list).await?;
        if !r.held && (!r.unseen.is_empty() || r.kept.len() != r.listed.len()) {
            due.push((space.clone(), r));
        }
    }
    Ok(due)
}

/// The due groups with their kept facts and unseen candidates, and every set. The oldest pending time is an
/// unseen candidate's creation, as UTC.
async fn resident_status(conn: &mut SqliteConnection, due: &[(String, Review)]) -> Result<Value> {
    let (mut owners, mut pending, mut oldest): (Vec<String>, Vec<Value>, Option<String>) =
        (vec![], vec![], None);
    for (space, r) in due {
        let owner = format!("space:{space}");
        pending.push(json!({"owner":owner,"kept":r.kept,"unseen":r.unseen}));
        owners.push(owner);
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
    Ok(json!({"due_owners":owners,"pending":pending,"oldest_pending_at":oldest,"sets":sets}))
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
/// Where Dream starts reading for an audience without a row: the newest finished run's snapshot.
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

/// What an index row shows a prompt, kept in the row from its first edit after a publication to the next one.
#[derive(Serialize, Deserialize)]
struct Published {
    window: Vec<i64>,
    memorable: Vec<Memorable>,
    months: BTreeMap<String, i64>,
    through: i64,
    as_of: Option<String>,
}
impl From<IndexRow> for Published {
    fn from(r: IndexRow) -> Self {
        Published {
            window: r.window().to_vec(),
            memorable: r.memorable,
            months: r.months,
            through: r.through,
            as_of: r.as_of,
        }
    }
}
/// None for an audience without a row, or whose row was created since the last publication.
async fn published_row(conn: &mut SqliteConnection, aud: &Audience) -> Result<Option<Published>> {
    let Some(row) =
        sqlx::query("SELECT * FROM memory_episode_indexes WHERE owner_kind=? AND owner_id=?")
            .bind(aud.kind())
            .bind(aud.id())
            .fetch_optional(&mut *conn)
            .await?
    else {
        return Ok(None);
    };
    Ok(match row.try_get::<Option<String>, _>("prompt_before")? {
        Some(saved) => serde_json::from_str(&saved)?,
        None => Some(decode(&row)?.into()),
    })
}

#[derive(Default)]
struct Rendered {
    index_text: String,
    memorable: Vec<i64>,
    window: Vec<i64>,
    through: i64,
}
impl Rendered {
    fn json(&self) -> Value {
        json!({"index_text":self.index_text,"memorable":self.memorable,"window":self.window,"through":self.through})
    }
}

/// The published index. A listed episode changed since is hidden, not replaced: its successor, like a new
/// episode, is listed by the next Dream.
async fn render_index(conn: &mut SqliteConnection, aud: &Audience, zone: &str) -> Result<Rendered> {
    let Some(row) = published_row(conn, aud).await? else {
        return Ok(Rendered::default());
    };
    let mut kept: Vec<i64> = row.memorable.iter().map(|m| m.fact_id).collect();
    let mut recent_kept = row.window;
    let listed: Vec<i64> = kept.iter().chain(&recent_kept).copied().collect();
    let facts = load(conn, zone, Scope::Numbers(listed.clone())).await?;
    let evidence = origins(conn, listed).await?;
    let shown = |n: &i64| {
        facts.get(n).is_some_and(|f| {
            f.published
                && f.eligible
                && f.owners().contains(aud)
                && evidence_fits(aud, evidence.get(n).map_or(&[][..], |e| e))
        })
    };
    kept.retain(shown);
    recent_kept.retain(shown);
    let by_key = |list: &mut Vec<i64>| list.sort_by_key(|n| facts[n].key());
    by_key(&mut kept);
    by_key(&mut recent_kept);
    let tz = zone
        .parse::<chrono_tz::Tz>()
        .map_err(|e| format!("time zone {zone}: {e}"))?;
    let as_of = row
        .as_of
        .as_deref()
        .and_then(|a| DateTime::parse_from_rfc3339(a).ok())
        .map(|a| a.with_timezone(&tz).date_naive());
    let line = |n: &i64, year: Option<i32>| {
        let f = &facts[n];
        let title = f
            .prompt_title
            .as_deref()
            .map(super::metadata::normalize)
            .filter(|t| !t.is_empty())
            .map(|title| title.chars().take(super::upkeep::NAME).collect::<String>())
            .unwrap_or_else(|| UNTITLED.into());
        let day = if year.is_none_or(|y| y == chrono::Datelike::year(&f.day)) {
            f.day.format("%m-%d").to_string()
        } else {
            f.day.to_string()
        };
        format!("- {day} {title}（fact:{n}）")
    };
    let months: Vec<(&String, &i64)> = row.months.iter().filter(|(_, c)| **c > 0).collect();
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
    Ok(Rendered {
        index_text: index.join("\n"),
        memorable: kept,
        window: recent_kept,
        through: row.through,
    })
}

/// The segments of one Main turn: the system tail, the resident segment and then the index. What is written
/// between two Dreams reaches Main only through search_memory. P1 and P2.1 render and degrade separately; only
/// the audience they share fails both. Every fact shown is bound to the turn as a tool read binds it, its
/// sources and the version shown, in the writer transaction that keeps its request, so erasing the fact by any
/// path cleans that request.
pub(crate) async fn turn(
    conn: &mut SqliteConnection,
    exec: &str,
    entry: &str,
    zone: &str,
) -> Result<String> {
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
    let index = match render_index(conn, &aud, zone).await {
        Ok(r) => {
            shown.extend(r.memorable.iter().chain(&r.window));
            r.index_text
        }
        Err(e) => {
            eprintln!("memory_episode_index_render_failed: {e}");
            String::new()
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
    Ok(tail.join("\n\n"))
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
    let before: Option<Published> = load_row(conn, aud).await?.map(Published::from);
    sqlx::query("INSERT INTO memory_episode_indexes(owner_kind,owner_id,prompt_before,recent,memorable,months,through,locked,revision,as_of,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,1,?,?,?)
        ON CONFLICT(owner_kind,owner_id) DO UPDATE SET prompt_before=coalesce(memory_episode_indexes.prompt_before,excluded.prompt_before),recent=excluded.recent,memorable=excluded.memorable,months=excluded.months,through=excluded.through,locked=excluded.locked,revision=revision+1,as_of=excluded.as_of,updated_at=excluded.updated_at")
        .bind(aud.kind()).bind(aud.id()).bind(serde_json::to_string(&before)?).bind(serde_json::to_string(&c.recent)?).bind(serde_json::to_string(&c.memorable)?).bind(serde_json::to_string(&c.months)?)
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

/// Every audience a run keeps: current rows, and audiences with a new episode, shown or hidden only reversibly,
/// which a row keeps in place (memory-v2 "Dream 收尾"). An episode is new when its root (followed back through
/// rewrites) is above the row's through, or without a row above the read watermark at begin (`mark`); nothing
/// above the snapshot is new in this run.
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
    let judged = brought(conn).await?;
    let is_new =
        |n: i64, through: i64| n <= snapshot && roots.of(n) > through && !judged.contains(&n);
    let mut owners: Vec<Audience> = rows.keys().cloned().collect();
    owners.extend(
        vis.kept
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

async fn running(conn: &mut SqliteConnection, run: &str) -> Result<Run> {
    let (snapshot, floor, mark): (i64, i64, i64) = sqlx::query_as(
        "SELECT snapshot,floor,mark FROM memory_dream_runs WHERE id=? AND status='running'",
    )
    .bind(run)
    .fetch_optional(&mut *conn)
    .await?
    .ok_or("no running Dream run of that ID")?;
    Ok(Run {
        snapshot,
        floor,
        mark,
    })
}

/// Begin records only bases: each audience's revision, lock, the watermark its reads use and a digest of what
/// the comparator reads, and each due group's revision, kept facts and unseen candidates. Nothing derived.
async fn dream_begin(conn: &mut SqliteConnection, zone: &str) -> Result<Value> {
    // A caller that stopped mid-run finishes it or fails it.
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
        sqlx::query("INSERT INTO memory_dream_audiences(run,owner_kind,owner_id,base_revision,base_locked,base_through,inputs) VALUES(?,?,?,?,?,?,?)")
            .bind(&run).bind(p.aud.kind()).bind(p.aud.id()).bind(p.revision()).bind(p.locked())
            .bind(p.row.as_ref().map_or(mark, |r| r.through)).bind(inputs(&vis, p)).execute(&mut *conn).await?;
        let (offerable, pool) = (p.offerable(), p.pool(&vis));
        let needs = !offerable.is_empty() && !p.locked();
        episodes.push(json!({"owner":p.aud.label(),"locked":p.locked(),"offerable":offerable,"pool":if needs {pool} else {vec![]},"room":p.room(),"needs_selection":needs}));
    }
    let due = due(conn).await?;
    for (space, r) in &due {
        sqlx::query(
            "INSERT INTO memory_dream_sets(run,space,base_revision,kept,unseen) VALUES(?,?,?,?,?)",
        )
        .bind(&run)
        .bind(space)
        .bind(r.revision)
        .bind(serde_json::to_string(&r.kept)?)
        .bind(serde_json::to_string(&r.unseen)?)
        .execute(&mut *conn)
        .await?;
    }
    let profiles = super::profiles::begin(conn, &run).await?;
    Ok(
        json!({"run":run,"snapshot":snapshot,"episodes":episodes,"resident":resident_status(conn, &due).await?,"profiles":profiles}),
    )
}

/// The caller's choices beside begin's bases, never a reason's text. A choice for an audience or a group the
/// run did not register refuses the whole call, so no part of it is recorded.
async fn record(conn: &mut SqliteConnection, run: &str, outcome: &Outcome) -> Result<Value> {
    for (label, selection) in &outcome.episodes {
        let (kind, id) = label.split_once(':').unwrap_or(("", label));
        let chosen = Chosen::from(selection.clone());
        let done = sqlx::query("UPDATE memory_dream_audiences SET selection=? WHERE run=? AND owner_kind=? AND owner_id=?")
            .bind(serde_json::to_string(&chosen)?).bind(run).bind(kind).bind(id).execute(&mut *conn).await?;
        if done.rows_affected() != 1 {
            return Err(format!("not_in_run: {label}").into());
        }
    }
    for (space, picked) in &outcome.resident {
        let done = sqlx::query(
            "UPDATE memory_dream_sets SET offered=?,fact_numbers=? WHERE run=? AND space=?",
        )
        .bind(serde_json::to_string(&picked.offered)?)
        .bind(serde_json::to_string(&picked.selected)?)
        .bind(run)
        .bind(space)
        .execute(&mut *conn)
        .await?;
        if done.rows_affected() != 1 {
            return Err(format!("not_in_run: space:{space}").into());
        }
    }
    let profiles = super::profiles::propose(conn, run, &outcome.profiles).await?;
    Ok(json!({
        "episodes": outcome.episodes.keys().collect::<Vec<_>>(),
        "resident": outcome.resident.keys().map(|s| owner_label(&Some(s.clone()))).collect::<Vec<_>>(),
        "profiles": profiles,
    }))
}

/// What begin recorded for one audience.
struct Base {
    aud: Audience,
    revision: i64,
    locked: bool,
    through: i64,
    inputs: String,
}
impl Base {
    fn read(r: &sqlx::sqlite::SqliteRow) -> Result<Self> {
        Ok(Base {
            aud: Audience::parse(r.try_get("owner_kind")?, r.try_get("owner_id")?)?,
            revision: r.try_get("base_revision")?,
            locked: r.try_get("base_locked")?,
            through: r.try_get("base_through")?,
            inputs: r.try_get("inputs")?,
        })
    }
}
enum Derived {
    Write(Content),
    Unchanged,
    Empty,
    Deferred,
    Rejected(&'static str),
    Conflict(&'static str),
}

/// A digest of what the comparator reads (A1 episode_selection._candidate: title, content and date, whitespace
/// folded, for each of the pool), with the leavers offered and the room, so a retitle, a correction or a change
/// in who leaves after begin shows. The run keeps no text.
fn inputs(vis: &Visible, plan: &Plan) -> String {
    let read: Vec<Value> = plan
        .pool(vis)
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
    let read = json!({"offerable":plan.offerable(),"pool":read,"room":plan.room()});
    format!("{:x}", Sha256::digest(read.to_string()))
}

/// The audience's plan while it is still what begin recorded, else why not: a changed owner, lock, revision or
/// anything the comparator reads means the caller compared something else.
fn unmoved<'a>(
    plan: Option<&'a Plan>,
    vis: &Visible,
    base: &Base,
) -> std::result::Result<&'a Plan, &'static str> {
    let plan = plan.ok_or("owner_gone")?;
    if plan.revision() != base.revision {
        Err("revision_changed")
    } else if plan.locked() != base.locked {
        Err("lock_changed")
    } else if inputs(vis, plan) != base.inputs {
        Err("pool_changed")
    } else {
        Ok(plan)
    }
}

/// One registered audience at finish: the row derived from the facts as they are now and the recorded
/// selection, at the snapshot, or why it publishes none. The row is left whole when the audience moved since
/// begin.
fn derive(
    plan: Option<&Plan>,
    vis: &Visible,
    base: &Base,
    selection: Option<&Chosen>,
    snapshot: i64,
    at: &str,
) -> Derived {
    let plan = match unmoved(plan, vis, base) {
        Ok(plan) => plan,
        Err(code) => return Derived::Conflict(code),
    };
    let offerable = plan.offerable();
    let (mut memorable, mut recent) = (plan.memorable.clone(), plan.recent.clone());
    if plan.locked() {
        // The owner holds the impressions: no comparison; leavers are archived.
        recent = plan.window();
    } else if !offerable.is_empty() {
        let Some(selection) = selection else {
            return Derived::Deferred;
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
            return Derived::Rejected(code);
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
            Derived::Unchanged
        }
        None if c.recent.is_empty() && c.memorable.is_empty() => Derived::Empty,
        _ => Derived::Write(c),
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

/// An empty row at the watermark an audience's reads used, so they do not follow the run's snapshot past
/// episodes nothing compared.
async fn hold_watermark(conn: &mut SqliteConnection, aud: &Audience, through: i64) -> Result<()> {
    let at = now();
    sqlx::query("INSERT INTO memory_episode_indexes(owner_kind,owner_id,through,revision,created_at,updated_at) VALUES(?,?,?,1,?,?)")
        .bind(aud.kind()).bind(aud.id()).bind(through).bind(&at).bind(&at).execute(&mut *conn).await?;
    Ok(())
}

/// Finish in one transaction: record the call's choices, then derive what the run's bases and the facts as
/// they are now allow, show prompts every edit made since the last publication, and end the run, which moves the
/// facts' own boundary (0080). Readers see all of it or, before this and after a refusal or a failed
/// run, none of it. Nothing derived is taken from an earlier step.
async fn dream_finish(
    conn: &mut SqliteConnection,
    run: &str,
    outcome: &Outcome,
    zone: &str,
) -> Result<Value> {
    let r = running(conn, run).await?;
    let status = outcome.status.as_deref().unwrap_or_default();
    if status == "failed" {
        super::profiles::withdraw(conn, run).await?;
    }
    let mut done = json!({"run":run,"status":status,"written":0,"unchanged":0,"deferred":[],"rejected":[],"conflicts":[],"locked":[],"resident":{"written":[],"rejected":[]}});
    if status != "failed" {
        let recorded = record(conn, run, outcome).await?;
        done["resident"] = publish_sets(conn, run).await?;
        publish_rows(conn, run, &r, zone, &mut done).await?;
        let mut profiles = super::profiles::finish(conn, run).await?;
        profiles["proposals"] = recorded["profiles"].clone();
        done["profiles"] = profiles;
        for (table, column) in [
            ("memory_resident_sets", "prompt_before"),
            ("memory_episode_indexes", "prompt_before"),
            ("memory_facts", "prompt_before_title"),
        ] {
            sqlx::query(&format!(
                "UPDATE {table} SET {column}=NULL WHERE {column} IS NOT NULL"
            ))
            .execute(&mut *conn)
            .await?;
        }
        crate::skills::directory::publish(conn, crate::settings::get().retrieval.skill_seats)
            .await?;
        // An episode that quotes no person's own words has nothing to distil: this run has read it.
        sqlx::query(
            "DELETE FROM memory_distill_unread WHERE NOT EXISTS(SELECT 1 FROM memory_evidence v
             JOIN events e ON e.id=v.event WHERE v.fact=memory_distill_unread.fact AND v.quote IS NOT NULL
             AND e.raw_actor IS NOT NULL)",
        )
        .execute(&mut *conn)
        .await?;
    }
    sqlx::query("DELETE FROM memory_dream_sets WHERE run=?")
        .bind(run)
        .execute(&mut *conn)
        .await?;
    sqlx::query("DELETE FROM memory_dream_profiles WHERE run=?")
        .bind(run)
        .execute(&mut *conn)
        .await?;
    sqlx::query("DELETE FROM memory_dream_audiences WHERE run=?")
        .bind(run)
        .execute(&mut *conn)
        .await?;
    sqlx::query("UPDATE memory_dream_runs SET status=?,completed_at=? WHERE id=?")
        .bind(status)
        .bind(now())
        .bind(run)
        .execute(&mut *conn)
        .await?;
    Ok(done)
}

/// Each registered group the caller chose for, against begin's base and the candidates now.
async fn publish_sets(conn: &mut SqliteConnection, run: &str) -> Result<Value> {
    let (mut written, mut rejected) = (vec![], vec![]);
    let groups = candidates(conn).await?;
    for row in sqlx::query("SELECT space,base_revision,kept,unseen,offered,fact_numbers FROM memory_dream_sets WHERE run=? AND offered IS NOT NULL ORDER BY space")
        .bind(run).fetch_all(&mut *conn).await?
    {
        let space: String = row.try_get("space")?;
        let base = SetBase {
            revision: row.try_get("base_revision")?,
            kept: serde_json::from_str(row.try_get("kept")?)?,
            unseen: serde_json::from_str(row.try_get("unseen")?)?,
        };
        let picked = Picked {
            offered: serde_json::from_str(row.try_get("offered")?)?,
            selected: serde_json::from_str(row.try_get("fact_numbers")?)?,
        };
        let owner = owner_label(&Some(space.clone()));
        let list = groups.get(&space).map_or(&[][..], |l| l);
        match dream_set(conn, &space, &base, &picked, list).await {
            Ok(_) => written.push(json!(owner)),
            Err(e) => rejected.push(json!({"owner":owner,"code":e.to_string()})),
        }
    }
    Ok(json!({"written":written,"rejected":rejected}))
}

/// Every registered audience's row, derived now from the facts and its recorded selection at the snapshot. One
/// deferred, refused or left whole keeps the watermark its reads used at begin, and one first seen after begin
/// keeps the read watermark at begin.
async fn publish_rows(
    conn: &mut SqliteConnection,
    run: &str,
    r: &Run,
    zone: &str,
    done: &mut Value,
) -> Result<()> {
    let (plans, vis) = prepare(conn, zone, r).await?;
    let by: HashMap<&Audience, &Plan> = plans.iter().map(|p| (&p.aud, p)).collect();
    let at = now();
    let (mut written, mut unchanged, mut registered) = (0, 0, HashSet::new());
    let (mut deferred, mut rejected, mut conflicts, mut locked) = (vec![], vec![], vec![], vec![]);
    for row in
        sqlx::query("SELECT * FROM memory_dream_audiences WHERE run=? ORDER BY owner_kind,owner_id")
            .bind(run)
            .fetch_all(&mut *conn)
            .await?
    {
        let base = Base::read(&row)?;
        let selection: Option<Chosen> = row
            .try_get::<Option<String>, _>("selection")?
            .map(|s| serde_json::from_str(&s))
            .transpose()?;
        let (aud, label) = (&base.aud, base.aud.label());
        if selection.is_some() && base.locked {
            locked.push(json!(label));
        }
        let valid = valid_owner(conn, aud).await?;
        let derived = if valid {
            derive(
                by.get(aud).copied(),
                &vis,
                &base,
                selection.as_ref(),
                r.snapshot,
                &at,
            )
        } else {
            Derived::Conflict("owner_gone")
        };
        let held = match derived {
            Derived::Write(c) => {
                write_row(conn, aud, &c).await?;
                written += 1;
                false
            }
            Derived::Unchanged => {
                sqlx::query("UPDATE memory_episode_indexes SET through=? WHERE owner_kind=? AND owner_id=? AND through<?")
                    .bind(r.snapshot).bind(aud.kind()).bind(aud.id()).bind(r.snapshot).execute(&mut *conn).await?;
                unchanged += 1;
                false
            }
            Derived::Empty => false,
            Derived::Deferred => {
                deferred.push(json!(label));
                true
            }
            Derived::Rejected(code) => {
                rejected.push(json!({"owner":label,"code":code}));
                true
            }
            Derived::Conflict(code) => {
                conflicts.push(json!({"owner":label,"code":code}));
                true
            }
        };
        if held && valid && load_row(conn, aud).await?.is_none() {
            hold_watermark(conn, aud, base.through).await?;
        }
        registered.insert(base.aud);
    }
    for p in &plans {
        if p.row.is_none() && !registered.contains(&p.aud) && valid_owner(conn, &p.aud).await? {
            hold_watermark(conn, &p.aud, r.mark).await?;
        }
    }
    done["written"] = json!(written);
    done["unchanged"] = json!(unchanged);
    done["deferred"] = json!(deferred);
    done["rejected"] = json!(rejected);
    done["conflicts"] = json!(conflicts);
    done["locked"] = json!(locked);
    Ok(())
}

/// Where people have pinned or locked these facts: their own core sets, every impression they chose beside them, and the
/// profiles they locked, each with the last version they wrote.
pub(super) async fn pins(conn: &mut SqliteConnection, facts: &[i64]) -> Result<BTreeSet<String>> {
    let rows: Vec<String> = sqlx::query_scalar(
        "WITH wanted(n) AS MATERIALIZED(SELECT value FROM json_each(?1))
         SELECT 'set:'||s.owner_kind||':'||coalesce(s.owner_space,'')||':'||s.revision FROM memory_resident_sets s,json_each(s.fact_numbers) j
          WHERE s.source='owner' AND j.value IN(SELECT n FROM wanted)
         UNION SELECT 'index:'||i.owner_kind||':'||i.owner_id||':'||json_extract(o.value,'$.fact_id') FROM memory_episode_indexes i,json_each(i.memorable) m,json_each(i.memorable) o
          WHERE (i.locked OR json_extract(o.value,'$.source')='owner') AND (i.locked OR json_extract(m.value,'$.source')='owner') AND json_extract(m.value,'$.fact_id') IN(SELECT n FROM wanted)
         UNION SELECT 'profile:'||p.audience||':'||p.person||':'||coalesce((SELECT max(w.version) FROM memory_profile_versions w WHERE w.person=p.person AND w.audience=p.audience AND w.source='owner'),0) FROM memory_profiles p JOIN memory_profile_versions v
          ON v.person=p.person AND v.audience=p.audience AND v.version=p.version,json_each(json_array(json(v.entries),json(v.topics))) part,
          json_each(part.value) e,json_each(e.value,'$.fact_ids') f WHERE p.locked AND f.value IN(SELECT n FROM wanted)",
    )
    .bind(serde_json::to_string(facts)?)
    .fetch_all(conn)
    .await?;
    Ok(rows.into_iter().collect())
}
/// What Dream has chosen of these facts now, by number, and how far it has looked, wherever they may be listed. An owner
/// that keeps a list by hand is left out.
pub(super) async fn choices(
    conn: &mut SqliteConnection,
    zone: &str,
    facts: &[i64],
) -> Result<Value> {
    let found = load(conn, zone, Scope::Numbers(facts.to_vec())).await?;
    let (mut sets, mut rows) = (vec![], vec![]);
    let spaces: BTreeSet<&String> = found
        .values()
        .filter(|f| f.scope == "group")
        .filter_map(|f| f.space.as_ref())
        .collect();
    for space in spaces {
        let set = load_set(conn, &Some(space.clone())).await?;
        if set["source"] == "owner" {
            continue;
        }
        let listed: Vec<i64> = serde_json::from_value(set["fact_ids"].clone()).unwrap_or_default();
        let listed: Vec<i64> = listed.into_iter().filter(|n| facts.contains(n)).collect();
        let through = set["considered_through"].as_i64().unwrap_or(0);
        sets.push(json!({"space":space,"listed":listed,"through":through}));
    }
    let owners: BTreeSet<Audience> = found
        .values()
        .filter(|f| f.listable)
        .flat_map(Fact::owners)
        .collect();
    for aud in owners {
        let row = load_row(conn, &aud).await?;
        if row.as_ref().is_some_and(|r| r.locked) {
            continue;
        }
        let through = match &row {
            Some(row) => row.through,
            None => watermark(conn).await?,
        };
        let memorable: Vec<&Memorable> = row
            .iter()
            .flat_map(|r| &r.memorable)
            .filter(|m| facts.contains(&m.fact_id))
            .collect();
        let recent: Vec<&i64> = row
            .iter()
            .flat_map(|r| &r.recent)
            .filter(|n| facts.contains(n))
            .collect();
        rows.push(json!({"kind":aud.kind(),"id":aud.id(),"memorable":memorable,"recent":recent,"through":through}));
    }
    Ok(json!({"sets":sets,"rows":rows}))
}
/// Undo the part an operation had in Dream's choices: `created` leaves every list, and each of `restored` has the place it
/// had by `choices` again. One nobody had looked at then is looked at again. Like every edit between two publications,
/// prompts show it from the next one on. When a place cannot be given back, because the list is full or somebody keeps it
/// by hand since, the answer says why, and the caller takes back all that was written.
pub(super) async fn put_back(
    conn: &mut SqliteConnection,
    zone: &str,
    choices: &Value,
    restored: &[i64],
    created: &[i64],
) -> Result<Option<&'static str>> {
    let missed = |then: &Value, now: i64| -> Vec<i64> {
        let then = then.as_i64().unwrap_or(0);
        restored
            .iter()
            .copied()
            .filter(|n| *n > then && *n <= now)
            .collect()
    };
    let groups = candidates(conn).await?;
    for old in choices["sets"].as_array().into_iter().flatten() {
        let space = old["space"].as_str().ok_or("space required")?.to_owned();
        let set = load_set(conn, &Some(space.clone())).await?;
        let listed: Vec<i64> = serde_json::from_value(old["listed"].clone())?;
        if set["source"] != "dream" {
            if listed.is_empty() {
                continue;
            }
            return Ok(Some("changed_since"));
        }
        let mut list: Vec<i64> = serde_json::from_value(set["fact_ids"].clone())?;
        let through = set["considered_through"].as_i64().unwrap_or(0);
        let found = list.clone();
        let mut at = list.iter().position(|n| created.contains(n));
        list.retain(|n| !created.contains(n));
        let able = groups.get(&space).map_or(&[][..], |l| l);
        list.retain(|n| able.contains(n));
        for n in listed {
            if able.contains(&n) && !list.contains(&n) {
                if list.len() >= MAX_SET {
                    return Ok(Some("no_place"));
                }
                let place = at.unwrap_or(list.len()).min(list.len());
                list.insert(place, n);
                at = at.map(|_| place + 1);
            }
        }
        let again = missed(&old["through"], through)
            .iter()
            .any(|n| able.contains(n) && !list.contains(n));
        let back = if again {
            old["through"].as_i64().unwrap_or(0)
        } else {
            through
        };
        if list != found || back != through {
            write_set(conn, &Some(space), &list, "dream", Some(back)).await?;
        }
    }
    let rows = choices["rows"].as_array().cloned().unwrap_or_default();
    if rows.is_empty() {
        return Ok(None);
    }
    let vis = visible(conn, zone).await?;
    for old in rows {
        let aud = Audience::parse(
            old["kind"].as_str().unwrap_or_default(),
            old["id"].as_str().unwrap_or_default(),
        )?;
        let chosen: Vec<Memorable> = serde_json::from_value(old["memorable"].clone())?;
        let Some(row) = load_row(conn, &aud).await?.filter(|r| !r.locked) else {
            if chosen.is_empty() {
                continue;
            }
            return Ok(Some("changed_since"));
        };
        let able = vis.kept.get(&aud).map_or(&[][..], |l| l);
        let (mut memorable, mut recent) = (row.memorable.clone(), row.recent.clone());
        memorable.retain(|m| !created.contains(&m.fact_id));
        recent.retain(|n| !created.contains(n));
        let mut waiting: Vec<i64> = serde_json::from_value(old["recent"].clone())?;
        for m in chosen {
            if memorable.iter().any(|x| x.fact_id == m.fact_id) || !able.contains(&m.fact_id) {
                continue;
            }
            if memorable.len() >= MEMORABLE {
                return Ok(Some("no_place"));
            }
            recent.retain(|n| *n != m.fact_id);
            memorable.push(m);
        }
        waiting.extend(missed(&old["through"], row.through));
        for n in waiting {
            if able.contains(&n)
                && !recent.contains(&n)
                && !memorable.iter().any(|m| m.fact_id == n)
            {
                recent.push(n);
            }
        }
        vis.sort(&mut recent);
        memorable.sort_by_key(|m| vis.facts.get(&m.fact_id).map(Fact::key));
        if memorable != row.memorable || recent != row.recent {
            let c = content(&vis, &aud, memorable, recent, row.through, false);
            write_row(conn, &aud, &c).await?;
        }
    }
    Ok(None)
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
            base_locked: Some(row.is_some_and(|r| r.locked)),
            through,
            recent,
            pool: Some(pool),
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
        let locked = row.as_ref().is_some_and(|r| r.locked);
        let own = plan.base_locked.zip(plan.pool.as_ref());
        // A plan holds for the snapshot it was generated at, which is the one the core generates now: a plan
        // moved to an older one could rewrite a row at a newer watermark with what that snapshot showed.
        let code = if plan.through > top {
            Some(("through_ahead", vec![]))
        } else if own.is_some() && plan.through < top {
            Some(("snapshot_moved", vec![]))
        } else if own.is_some_and(|(base, _)| base != locked) {
            Some(("lock_changed", vec![]))
        } else if row.as_ref().map_or(0, |r| r.revision) != plan.base_revision {
            Some(("revision_changed", vec![]))
        } else if locked {
            // A locked row takes only the owner's own `set`, never a generated plan.
            Some(("locked", vec![]))
        } else if let Some((_, pool)) = own {
            let (recent, offered, generated) =
                plan_for(&vis, row.as_ref(), &current, &aud, plan.through);
            if (&recent, &offered, &generated) == (&plan.recent, pool, &plan.generated) {
                check_memorable(&vis, &aud, &plan.memorable)
            } else {
                Some(("plan_changed", vec![]))
            }
        } else {
            check_memorable(&vis, &aud, &plan.memorable).or_else(|| {
                let shown = vis.by.get(&aud).cloned().unwrap_or_default();
                let missing: Vec<i64> = plan
                    .recent
                    .iter()
                    .copied()
                    .filter(|n| !shown.contains(n))
                    .collect();
                (!missing.is_empty()).then_some(("unavailable_fact", missing))
            })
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
                            source: if plan.generated.contains(n) {
                                "dream"
                            } else {
                                "owner"
                            }
                            .into(),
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
            &content(
                &vis,
                &aud,
                memorable,
                recent,
                plan.through.max(row.as_ref().map_or(0, |r| r.through)),
                edited,
            ),
        )
        .await?;
        applied
            .push(json!({"owner":plan.owner,"revision":revision,"edited":edited,"locked":edited}));
    }
    Ok(json!({"applied":applied,"rejected":rejected}))
}
