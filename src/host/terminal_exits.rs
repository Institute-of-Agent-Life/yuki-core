//! Follows every command the Host sent until nothing more is expected of it, whatever its first answer said:
//! one that has no known run is looked up under its original request, never sent again; one that goes on stops
//! with its Work where it was told to; an exit is acknowledged only after the Host stored it. All of it is
//! read from the records, so a restart goes on where the last pass ended.
use super::{
    Change,
    personal::{
        credentials::{self, Purpose},
        device_link::{self, Answer},
        devices_api,
    },
    terminal_work::{Exit, Found, WAITED, carried, forgotten},
    write,
};
use crate::{Result, store::Store};
use serde_json::{Value, json};
use sqlx::Row;
use std::{
    collections::{HashMap, HashSet},
    sync::LazyLock,
    time::Duration,
};

const POLL: Duration = Duration::from_secs(2);
const SLOWEST: Duration = Duration::from_secs(30);
/// Passes in a row that must miss a command before nothing is left to tell its outcome: one may still be on
/// its way when the first asks.
const MISSES: u8 = 3;
/// Passes between two looks at the commands whose exit the Manager is to report by itself.
const SWEEP: u32 = 30;
/// The Connector's own words for a command nothing on its computer can say more of.
const OVER: [&str; 2] = ["process_owner_lost", "terminal_observation_lost"];
const NOT_FOUND: &str = "original_request_not_found";
/// Seconds after which a command is given up when whoever answers for its place cannot say how it stands: it
/// is only starting there, its place gives no usable answer, or another Manager answers now.
const UNTOLD: i64 = 600;
/// The same where nobody answers at all. A laptop stays closed over a weekend.
const AWAY: i64 = 7 * 24 * 3600;
/// Seconds a computer has to answer.
const ANSWER: f64 = 15.0;

pub(crate) fn start(store: Store) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        // A computer that does not answer holds up nothing in the environment.
        tokio::join!(environment(&store), computers(&store), finishes(&store));
    })
}

/// The next delay, and one line when passes begin to fail.
fn pace(delay: Duration, failed: bool, reported: &mut bool, place: &str) -> Duration {
    if failed && !*reported {
        eprintln!("commands {place} could not be followed; retrying");
    }
    *reported = failed;
    if failed {
        (delay * 2).min(SLOWEST)
    } else {
        POLL
    }
}
async fn environment(store: &Store) {
    let (mut delay, mut reported, mut follow) = (POLL, false, Environment::default());
    loop {
        tokio::time::sleep(delay).await;
        let failed = follow.pass(store).await.is_err();
        delay = pace(delay, failed, &mut reported, "in the environment");
    }
}
async fn computers(store: &Store) {
    let (mut delay, mut reported, mut follow) = (POLL, false, Computers::default());
    loop {
        tokio::time::sleep(delay).await;
        let failed = follow.pass(store).await.is_err();
        delay = pace(delay, failed, &mut reported, "on personal computers");
    }
}

/// An accepted finish commits with the word that ends what it waits for. This one is for what goes away without
/// a word: a command that is forgotten, or whose environment is not configured any more.
async fn finishes(store: &Store) {
    let (mut delay, mut reported) = (POLL, false);
    loop {
        tokio::time::sleep(delay).await;
        let failed = commit(store).await.is_err();
        delay = pace(
            delay,
            failed,
            &mut reported,
            "that a finished task waited for",
        );
    }
}
async fn commit(store: &Store) -> Result<()> {
    let mut db = store.readers().acquire().await?;
    let works = crate::work::releasable(&mut db).await?;
    drop(db);
    let mut failure = None;
    for work in works {
        if let Err(error) = tell(store, Found::Released { work }).await {
            failure = Some(error);
        }
    }
    failure.map_or(Ok(()), Err)
}

async fn tell(store: &Store, found: Found) -> Result<bool> {
    Ok(write(store, Change::CommandFound(found)).await? == true)
}

/// How a followed command stands in its record: the columns of `STAND`.
struct Stand {
    handle: String,
    /// It was given up already; a late word of it still counts.
    lost: bool,
    /// Somebody waits for its end. Nothing else gives it up.
    waited: bool,
    doubt: Option<String>,
    /// For how many seconds.
    doubted: Option<i64>,
}
static STAND: LazyLock<String> = LazyLock::new(|| {
    format!(
        "t.handle,t.stage='unknown' AS lost,{WAITED} AS waited,t.doubt,unixepoch()-t.doubted AS doubted"
    )
});
impl Stand {
    fn of(row: &sqlx::sqlite::SqliteRow) -> Self {
        Self {
            handle: row.get("handle"),
            lost: row.get("lost"),
            waited: row.get("waited"),
            doubt: row.get("doubt"),
            doubted: row.get("doubted"),
        }
    }
    /// Whoever answered does not know. After a while the outcome is unknown.
    async fn untold(&self, store: &Store, reason: &'static str) -> Result<()> {
        self.doubt(store, "untold", UNTOLD, reason).await
    }
    /// Nobody answers.
    async fn away(&self, store: &Store) -> Result<()> {
        self.doubt(store, "away", AWAY, "place_unreachable").await
    }
    async fn doubt(
        &self,
        store: &Store,
        doubt: &'static str,
        limit: i64,
        reason: &'static str,
    ) -> Result<()> {
        let handle = self.handle.clone();
        if self.lost {
            return Ok(());
        }
        // Going away begins no new wait for one that was in doubt already.
        let begun = self
            .doubt
            .as_deref()
            .is_some_and(|known| known == doubt || doubt == "away");
        if !begun {
            tell(store, Found::Doubted { handle, doubt }).await?;
        } else if self.waited && self.doubted.is_some_and(|seconds| seconds > limit) {
            let settled = false;
            let lost = Found::Lost {
                handle,
                reason,
                settled,
            };
            tell(store, lost).await?;
        }
        Ok(())
    }
}

/// Commands that were looked for in vain, by their request: who said so, what it said, and how often in a row.
#[derive(Default)]
struct Missing(HashMap<String, (String, &'static str, u8)>);
impl Missing {
    /// Whether this miss is one too many. Another place, connection or reason begins the count anew.
    fn out(&mut self, handle: &str, asked: &str, reason: &'static str) -> bool {
        let (known, said, misses) = self.0.entry(handle.to_owned()).or_default();
        if known != asked || *said != reason {
            (*known, *said, *misses) = (asked.to_owned(), reason, 0);
        }
        *misses += 1;
        if *misses < MISSES {
            return false;
        }
        self.0.remove(handle);
        true
    }
    /// Any other answer, and silence, begin it anew too.
    fn seen(&mut self, handle: &str) {
        self.0.remove(handle);
    }
}

#[derive(Default)]
struct Environment {
    /// Where the next page of the Manager's outbox begins.
    after: i64,
    /// The Manager that answered last.
    manager: Option<String>,
    passes: u32,
    missing: Missing,
}
impl Environment {
    async fn pass(&mut self, store: &Store) -> Result<()> {
        if !devices_api::managed() {
            return self.unmanaged(store).await;
        }
        self.passes += 1;
        let sweep = self.passes.is_multiple_of(SWEEP);
        // One that is lost, or whose source was forgotten, is only asked for now and then.
        let open: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM terminal_work_calls t JOIN host_calls c USING(handle) WHERE t.stage IS NOT NULL AND t.settled=0 AND t.device IS NULL AND c.state NOT IN('queued','not_dispatched') AND (t.stage!='unknown' OR ?))")
            .bind(sweep)
            .fetch_one(store.readers())
            .await?;
        if !open {
            return Ok(());
        }
        // One refusal starves no other step.
        let looked = self.look(store, sweep).await;
        let drained = self.drain(store).await;
        let stopped = stop(store, self.manager.as_deref()).await;
        let acknowledged = acknowledge(store, self.manager.as_deref()).await;
        looked.and(drained).and(stopped).and(acknowledged)
    }

    /// No Manager is configured: nobody answers for the commands that are still open.
    async fn unmanaged(&mut self, store: &Store) -> Result<()> {
        let sql = format!(
            "SELECT {} FROM terminal_work_calls t JOIN host_calls c USING(handle)
             WHERE t.settled=0 AND t.device IS NULL AND c.state IN('confirmed','failed','unknown')
             AND t.stage IN('sent','bound')",
            *STAND
        );
        let commands = sqlx::query(&sql).fetch_all(store.readers()).await?;
        let mut failure = None;
        for stand in commands.iter().map(Stand::of) {
            self.missing.seen(&stand.handle);
            if let Err(error) = stand.away(store).await {
                failure = Some(error);
            }
        }
        failure.map_or(Ok(()), Err)
    }

    /// Ask for each command without a known run, once nobody hands it over any more, under its original
    /// request. Now and then the others are asked for too: a Manager that lost its records reports no exit.
    async fn look(&mut self, store: &Store, sweep: bool) -> Result<()> {
        let sql = format!(
            "SELECT {},c.state='failed' AND t.run IS NULL AS failed,t.manager
             FROM terminal_work_calls t JOIN host_calls c USING(handle)
             WHERE t.settled=0 AND t.device IS NULL AND c.state IN('confirmed','failed','unknown')
             AND (t.stage='sent' OR ? AND t.stage IN('bound','unknown'))",
            *STAND
        );
        let commands = sqlx::query(&sql)
            .bind(sweep)
            .fetch_all(store.readers())
            .await?;
        let (mut failure, mut silent, mut again) = (None, false, false);
        for row in &commands {
            let stand = Stand::of(row);
            let (failed, went): (bool, Option<String>) = (row.get("failed"), row.get("manager"));
            let handle = stand.handle.clone();
            if carried(&handle) {
                continue;
            }
            if silent {
                self.missing.seen(&handle);
                stand.away(store).await?;
                continue;
            }
            let args = json!({"request_id":handle});
            let found = match devices_api::rpc("get_code_run_by_request", args, &handle).await {
                Ok(found) => found,
                Err(error) => {
                    self.missing.seen(&handle);
                    stand.away(store).await?;
                    (failure, silent) = (Some(error), true);
                    continue;
                }
            };
            let manager = found["manager"].as_str().map(str::to_owned);
            let run = found["run_id"].as_str();
            let told = if let Some(mut exit) = Exit::of(&handle, &found) {
                self.missing.seen(&handle);
                exit.manager = manager;
                end(store, exit).await
            } else if let Some(run) = run.filter(|_| found["pending"] == true) {
                self.missing.seen(&handle);
                let run = run.to_owned();
                let found = Found::Runs {
                    handle,
                    run,
                    manager,
                };
                tell(store, found).await.map(|_| ())
            } else if found["error"] == "unknown_request" {
                // Only the store it went to knows that there was no such command: another one never had it,
                // and one without a name cannot be told from another.
                let Some(asked) = manager.filter(|asked| went.as_ref() == Some(asked)) else {
                    self.missing.seen(&handle);
                    if let Err(error) = stand.untold(store, "original_manager_replaced").await {
                        failure = Some(error);
                    }
                    continue;
                };
                if self.missing.out(&handle, &asked, NOT_FOUND) {
                    // An error, and no run behind it: it was refused.
                    let found = if failed {
                        Found::Refused { handle }
                    } else {
                        Found::Lost {
                            handle,
                            reason: NOT_FOUND,
                            settled: true,
                        }
                    };
                    tell(store, found).await.map(|_| ())
                } else {
                    again = sweep;
                    Ok(())
                }
            } else {
                self.missing.seen(&handle);
                stand.untold(store, "outcome_not_reported").await
            };
            if let Err(error) = told {
                failure = Some(error);
            }
        }
        if again {
            // The next pass asks for them again.
            self.passes -= 1;
        }
        failure.map_or(Ok(()), Err)
    }

    /// One page of the Manager's outbox, and which Manager it is. A record that is not this Host's stays
    /// there, and the next pass goes on behind it, back to the start after the last page.
    async fn drain(&mut self, store: &Store) -> Result<()> {
        let page = devices_api::rpc(
            "list_code_completions",
            json!({"after":self.after}),
            "completion-read",
        )
        .await?;
        self.manager = page["manager"].as_str().map(str::to_owned);
        let events = page["events"].as_array().ok_or("invalid completion page")?;
        let next = page["next_cursor"].as_i64().unwrap_or(0);
        let more = page["has_more"] == true;
        if more && next <= self.after {
            return Err("invalid completion cursor".into());
        }
        let mut failure = None;
        for event in events {
            if let Err(error) = receive(store, event, self.manager.as_deref()).await {
                failure = Some(error);
            }
        }
        self.after = if more { next } else { 0 };
        failure.map_or(Ok(()), Err)
    }
}

async fn receive(store: &Store, event: &Value, manager: Option<&str>) -> Result<()> {
    let request = event["request_id"].as_str().ok_or("invalid completion")?;
    let Some(mut exit) = Exit::of(request, &event["result"]) else {
        return Ok(());
    };
    if event["run_id"] != exit.run.as_str() {
        return Err("completion of another run".into());
    }
    exit.manager = manager.map(str::to_owned);
    end(store, exit).await
}

/// Store an exit, then let the Manager forget it. One of a launch that is not this Host's stays there.
async fn end(store: &Store, exit: Exit) -> Result<()> {
    let (handle, run, manager) = (exit.handle.clone(), exit.run.clone(), exit.manager.clone());
    if !tell(store, Found::Ended(exit)).await? {
        return Ok(());
    }
    release(store, handle, &run, manager.as_deref()).await
}
/// Settled only by the Manager that has the exit: `holder` where it is known.
async fn release(store: &Store, handle: String, run: &str, holder: Option<&str>) -> Result<()> {
    let answer = devices_api::rpc(
        "ack_code_completion",
        json!({"run_id":run}),
        "completion-ack",
    )
    .await?;
    let asked = answer["manager"].as_str();
    if holder.is_some() && holder != asked {
        // Another one answers now. The exit waits where it is.
        return Ok(());
    }
    // The one that had it keeps no exit of it any more.
    let gone = answer["error"] == "unknown_run" && holder.is_some();
    if answer["acknowledged"] != true && !gone {
        return Err("completion was not acknowledged".into());
    }
    tell(store, Found::Settled { handle }).await?;
    Ok(())
}
/// Acknowledge the exits that are stored already, read by a call or by a Host that stopped before this, to
/// the Manager that answers now.
async fn acknowledge(store: &Store, manager: Option<&str>) -> Result<()> {
    let ended: Vec<(String, String, Option<String>)> = sqlx::query_as("SELECT handle,run,manager FROM terminal_work_calls WHERE stage='ended' AND settled=0 AND device IS NULL AND (manager IS NULL OR manager=?)")
        .bind(manager)
        .fetch_all(store.readers())
        .await?;
    let mut failure = None;
    for (handle, run, holder) in ended {
        if let Err(error) = release(store, handle, &run, holder.as_deref()).await {
            failure = Some(error);
        }
    }
    failure.map_or(Ok(()), Err)
}

/// Commands to stop with their Work: what one that failed or was cancelled left running, and what a finished
/// one asked to close. A command without a Work is nobody's to stop. One that is `forgotten` is not known any
/// more, which is asked before each order.
const STOPPING: &str =
    "(w.status IN('failed','cancelled') OR (w.status='completed' AND t.finish='close'))";

/// Only the Manager that has a command can stop it.
async fn stop(store: &Store, manager: Option<&str>) -> Result<()> {
    let sql = format!(
        "SELECT t.handle,t.run,CASE w.status WHEN 'completed' THEN 'close' ELSE 'cancel' END,c.execution,t.work
         FROM terminal_work_calls t JOIN host_calls c USING(handle) JOIN work_nodes w ON w.id=t.work
         WHERE t.stage='bound' AND t.device IS NULL AND (t.manager IS NULL OR t.manager=?) AND {STOPPING}"
    );
    let commands: Vec<(String, String, String, String, String)> = sqlx::query_as(&sql)
        .bind(manager)
        .fetch_all(store.readers())
        .await?;
    let mut failure = None;
    for (handle, run, action, exec, work) in commands {
        let mut db = store.readers().acquire().await?;
        let gone = forgotten(&mut db, &exec, Some(&work)).await?;
        drop(db);
        if gone {
            continue;
        }
        // One refusal starves no other command.
        if let Err(error) = control(store, &handle, &run, &action).await {
            failure = Some(error);
        }
    }
    failure.map_or(Ok(()), Err)
}

async fn control(store: &Store, handle: &str, run: &str, action: &str) -> Result<()> {
    let answer = devices_api::rpc(
        "terminal_control",
        json!({"run_id":run,"action":action}),
        &format!("worker-{action}:{run}"),
    )
    .await?;
    if let Some(exit) = Exit::of(handle, &answer) {
        return end(store, exit).await;
    }
    if answer["error"].is_string() {
        return Err("the Manager refused to stop a command".into());
    }
    Ok(())
}

/// Commands on people's own computers, through the Connector each is connected with. An exit comes as the
/// Connector's own report, which it keeps until the Host has it; what is asked here is what no report says.
#[derive(Default)]
struct Computers {
    passes: u32,
    missing: Missing,
    /// The connection on which a command was last seen running.
    seen: HashMap<String, String>,
    /// The connection on which it took the order to stop.
    stopped: HashMap<String, String>,
    /// Those whose last order to stop came back as failed or as unknown. The Connector answers that request
    /// with the same receipt for ever.
    refused: HashSet<String>,
    /// Those that got a new order since the last sweep.
    renewed: HashSet<String>,
}
struct Remote {
    stand: Stand,
    device: String,
    bound: bool,
    revoked: bool,
    connection: Option<String>,
    stop: Option<String>,
    /// How many orders to stop it were refused.
    stops: i64,
    exec: String,
    work: Option<String>,
}
impl Computers {
    async fn pass(&mut self, store: &Store) -> Result<()> {
        self.passes += 1;
        let sweep = self.passes.is_multiple_of(SWEEP);
        if sweep {
            // What was running may have ended without a report.
            self.seen.clear();
            self.renewed.clear();
        }
        let sql = format!(
            "SELECT {},t.device,t.stage='bound' AS bound,d.revoked IS NOT NULL AS revoked,l.connection,t.stops,c.execution,t.work,
              CASE WHEN {STOPPING} THEN CASE w.status WHEN 'completed' THEN 'close' ELSE 'cancel' END END AS stop
             FROM terminal_work_calls t JOIN host_calls c USING(handle)
             JOIN personal_devices d ON d.id=t.device
             LEFT JOIN agent_links l ON l.device=t.device LEFT JOIN work_nodes w ON w.id=t.work
             WHERE t.settled=0 AND c.state IN('confirmed','failed','unknown')
             AND (t.stage IN('sent','bound') OR ? AND t.stage='unknown' AND t.doubt IS NOT NULL)",
            *STAND
        );
        let commands: Vec<Remote> = sqlx::query(&sql)
            .bind(sweep)
            .fetch_all(store.readers())
            .await?
            .iter()
            .map(|row| Remote {
                stand: Stand::of(row),
                device: row.get("device"),
                bound: row.get("bound"),
                revoked: row.get("revoked"),
                connection: row.get("connection"),
                stop: row.get("stop"),
                stops: row.get("stops"),
                exec: row.get("execution"),
                work: row.get("work"),
            })
            .collect();
        let known = |handle: &String| commands.iter().any(|c| c.stand.handle == *handle);
        self.seen.retain(|handle, _| known(handle));
        self.stopped.retain(|handle, _| known(handle));
        self.refused.retain(|handle| known(handle));
        let mut failure = None;
        for command in commands.iter().filter(|c| !carried(&c.stand.handle)) {
            if let Err(error) = self.follow(store, command).await {
                failure = Some(error);
            }
        }
        failure.map_or(Ok(()), Err)
    }

    async fn follow(&mut self, store: &Store, command: &Remote) -> Result<()> {
        let handle = command.stand.handle.clone();
        if command.revoked {
            let (reason, settled) = ("device_authorization_ended", true);
            let lost = Found::Lost {
                handle,
                reason,
                settled,
            };
            tell(store, lost).await?;
            return Ok(());
        }
        // A computer that is away keeps its command, and is asked when it is back.
        let Some(connection) = &command.connection else {
            self.missing.seen(&handle);
            return command.stand.away(store).await;
        };
        let mut db = store.readers().acquire().await?;
        let here = devices_api::online(connection)
            && credentials::device(&mut db, &command.device, Purpose::Connector)
                .await
                .is_ok();
        drop(db);
        if !here {
            self.missing.seen(&handle);
            return command.stand.away(store).await;
        }
        if !command.bound || self.seen.get(&handle) != Some(connection) {
            if !self.look(store, command, connection).await? {
                return Ok(());
            }
            self.seen.insert(handle.clone(), connection.clone());
        }
        let Some(action) = &command.stop else {
            return Ok(());
        };
        if self.stopped.get(&handle) == Some(connection) {
            return Ok(());
        }
        let mut db = store.readers().acquire().await?;
        let gone = forgotten(&mut db, &command.exec, command.work.as_deref()).await?;
        drop(db);
        if gone {
            return Ok(());
        }
        // The Connector answers a repeated request with the original receipt. After one that says it failed the
        // command was looked at and still runs, so the next order is a new request, under a number the record
        // keeps. Without any receipt it stays the same one.
        let mut stops = command.stops;
        if self.refused.contains(&handle) {
            if !self.renewed.insert(handle.clone()) {
                return Ok(());
            }
            let again = handle.clone();
            if !tell(store, Found::Unstopped { handle: again }).await? {
                return Ok(());
            }
            self.refused.remove(&handle);
            stops += 1;
        }
        let mut id = format!("worker-{action}:{handle}");
        if stops > 0 {
            id = format!("{id}:{stops}");
        }
        let wire =
            json!({"resource":"terminal","action":action,"run_id":handle,"arguments":{"text":""}});
        let answer = device_link::ask(store, &command.device, id, wire, ANSWER).await?;
        let Answer::Said(said) = answer else {
            return Ok(());
        };
        if let Some(exit) = Exit::of(&handle, &said) {
            tell(store, Found::Ended(exit)).await?;
        } else if said.get("error").is_some_and(|error| !error.is_null())
            || matches!(
                said["status"].as_str(),
                None | Some("unknown" | "not_found" | "failed")
            )
        {
            // Whether it still runs is looked at first.
            self.seen.remove(&handle);
            self.refused.insert(handle);
        } else {
            self.stopped.insert(handle, connection.clone());
        }
        Ok(())
    }

    /// Ask the Connector for the original request. Whether the command runs there. Its journal says how the
    /// command ended or that it was refused; that something still owns the process, only a read says.
    async fn look(&mut self, store: &Store, command: &Remote, connection: &str) -> Result<bool> {
        let (stand, device) = (&command.stand, &command.device);
        let handle = stand.handle.clone();
        let get = json!({"resource":"terminal","action":"get","run_id":handle,
            "arguments":{"operation_id":handle}});
        let Answer::Said(said) =
            device_link::ask(store, device, format!("{handle}:look"), get, ANSWER).await?
        else {
            self.missing.seen(&handle);
            stand.away(store).await?;
            return Ok(false);
        };
        if let Some(exit) = Exit::of(&handle, &said) {
            tell(store, Found::Ended(exit)).await?;
            return Ok(false);
        }
        if said["admitted"] == false && said["status"] == "failed" {
            tell(store, Found::Refused { handle }).await?;
            return Ok(false);
        }
        if said["reason"] == "original_dispatch_not_confirmed" {
            // It is starting there, or its start was cut short: the Connector says the same of both, and a
            // read would call the first one lost.
            self.missing.seen(&handle);
            stand.untold(store, "start_not_confirmed").await?;
            return Ok(false);
        }
        let mut reason = NOT_FOUND;
        if said["status"] != "not_found" {
            let read =
                json!({"resource":"terminal","action":"read","run_id":handle,"arguments":{}});
            let id = format!("{handle}:owner");
            let Answer::Said(said) = device_link::ask(store, device, id, read, ANSWER).await?
            else {
                self.missing.seen(&handle);
                stand.away(store).await?;
                return Ok(false);
            };
            if let Some(exit) = Exit::of(&handle, &said) {
                tell(store, Found::Ended(exit)).await?;
                return Ok(false);
            }
            if said["status"] == "running" && said["pending"] == true {
                self.missing.seen(&handle);
                let (run, manager) = (handle.clone(), None);
                let found = Found::Runs {
                    handle,
                    run,
                    manager,
                };
                tell(store, found).await?;
                return Ok(true);
            }
            // Nothing there owns the process any more, or its observation broke off. Any other word says only
            // that this look told nothing.
            let over = OVER.into_iter().find(|over| said["reason"] == *over);
            let Some(over) = over.filter(|_| said["status"] == "unknown") else {
                self.missing.seen(&handle);
                stand.untold(store, "outcome_not_reported").await?;
                return Ok(false);
            };
            reason = over;
        }
        if self.missing.out(&handle, connection, reason) {
            let settled = true;
            let lost = Found::Lost {
                handle,
                reason,
                settled,
            };
            tell(store, lost).await?;
        }
        Ok(false)
    }
}
