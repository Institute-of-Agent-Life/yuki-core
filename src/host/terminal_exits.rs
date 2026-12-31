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
    terminal_work::{Exit, Found, carried},
    write,
};
use crate::{Result, store::Store};
use serde_json::{Value, json};
use sqlx::Row;
use std::{
    collections::{HashMap, HashSet},
    time::{Duration, Instant},
};

const POLL: Duration = Duration::from_secs(2);
const SLOWEST: Duration = Duration::from_secs(30);
/// Passes in a row that must miss a command before nothing is left to tell its outcome: one may still be on
/// its way when the first asks.
const MISSES: u8 = 3;
/// Passes between two looks at the commands whose exit the Manager is to report by itself.
const SWEEP: u32 = 30;
/// How long a command may stay without a word of its start on a computer whose Connector does not tell a
/// start under way from one that was cut short.
const START: Duration = Duration::from_secs(600);
/// Seconds a computer has to answer.
const ANSWER: f64 = 15.0;

pub(crate) fn start(store: Store) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        // A computer that does not answer holds up nothing in the environment.
        tokio::join!(environment(&store), computers(&store));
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

async fn tell(store: &Store, found: Found) -> Result<bool> {
    Ok(write(store, Change::CommandFound(found)).await? == true)
}

/// Commands that were looked for in vain, by their request and by who had none.
#[derive(Default)]
struct Missing(HashMap<String, (Option<String>, u8)>);
impl Missing {
    /// Whether this miss is one too many. Another Manager's word begins the count anew.
    fn out(&mut self, handle: &str, asked: Option<&str>) -> bool {
        let (known, misses) = self.0.entry(handle.to_owned()).or_default();
        if known.as_deref() != asked {
            (*known, *misses) = (asked.map(str::to_owned), 0);
        }
        *misses += 1;
        if *misses < MISSES {
            return false;
        }
        self.0.remove(handle);
        true
    }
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
/// A command to look for: its request, whether its call failed without a run, and the Manager it went to.
type Sought = (String, bool, Option<String>);
impl Environment {
    async fn pass(&mut self, store: &Store) -> Result<()> {
        if !devices_api::managed() {
            return Ok(());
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

    /// Ask for each command without a known run, once nobody hands it over any more, under its original
    /// request. Now and then the others are asked for too: a Manager that lost its records reports no exit.
    async fn look(&mut self, store: &Store, sweep: bool) -> Result<()> {
        let commands: Vec<Sought> = sqlx::query_as("SELECT t.handle,c.state='failed' AND t.run IS NULL,t.manager FROM terminal_work_calls t JOIN host_calls c USING(handle) WHERE t.settled=0 AND t.device IS NULL AND c.state IN('confirmed','failed','unknown') AND (t.stage='sent' OR ? AND t.stage IN('bound','unknown'))")
            .bind(sweep)
            .fetch_all(store.readers())
            .await?;
        let (mut failure, mut again) = (None, false);
        for (handle, failed, went) in commands {
            if carried(&handle) {
                continue;
            }
            let found = devices_api::rpc(
                "get_code_run_by_request",
                json!({"request_id":handle}),
                &handle,
            )
            .await?;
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
                if went.is_some() && went != manager {
                    // Another Manager never had it, and cannot know what became of it.
                    self.missing.seen(&handle);
                    Ok(())
                } else if self.missing.out(&handle, manager.as_deref()) {
                    // An error, and no run behind it: it was refused.
                    let found = if failed {
                        Found::Refused { handle }
                    } else {
                        Found::Lost {
                            handle,
                            reason: "original_request_not_found",
                            settled: went == manager,
                        }
                    };
                    tell(store, found).await.map(|_| ())
                } else {
                    again = sweep;
                    Ok(())
                }
            } else {
                Ok(())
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
/// one asked to close. A command without a Work is nobody's to stop; one whose sources were forgotten is not
/// known any more.
const STOPPING: &str =
    "(w.status IN('failed','cancelled') OR (w.status='completed' AND t.finish='close'))
    AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source
      OR i.source IN(SELECT event FROM main_dependencies WHERE execution=x.id)
      OR i.source IN(SELECT event FROM work_sources WHERE work=w.id))";

/// Only the Manager that has a command can stop it.
async fn stop(store: &Store, manager: Option<&str>) -> Result<()> {
    let sql = format!(
        "SELECT t.handle,t.run,CASE w.status WHEN 'completed' THEN 'close' ELSE 'cancel' END
         FROM terminal_work_calls t JOIN host_calls c USING(handle)
         JOIN executions x ON x.id=c.execution JOIN work_nodes w ON w.id=t.work
         WHERE t.stage='bound' AND t.device IS NULL AND (t.manager IS NULL OR t.manager=?) AND {STOPPING}"
    );
    let commands: Vec<(String, String, String)> = sqlx::query_as(&sql)
        .bind(manager)
        .fetch_all(store.readers())
        .await?;
    let mut failure = None;
    for (handle, run, action) in commands {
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
    /// Since when a command has only been known to have arrived there.
    starting: HashMap<String, Instant>,
    /// The connection on which a command was last seen running.
    seen: HashMap<String, String>,
    /// The connection on which it took the order to stop.
    stopped: HashMap<String, String>,
    /// Those that refused it since the last sweep.
    unmoved: HashSet<String>,
}
struct Remote {
    handle: String,
    device: String,
    bound: bool,
    revoked: bool,
    connection: Option<String>,
    stop: Option<String>,
}
impl Computers {
    async fn pass(&mut self, store: &Store) -> Result<()> {
        self.passes += 1;
        if self.passes.is_multiple_of(SWEEP) {
            // What was running may have ended without a report.
            self.seen.clear();
            self.unmoved.clear();
        }
        let sql = format!(
            "SELECT t.handle,t.device,t.stage='bound' AS bound,d.revoked IS NOT NULL AS revoked,l.connection,
              CASE WHEN {STOPPING} THEN CASE w.status WHEN 'completed' THEN 'close' ELSE 'cancel' END END AS stop
             FROM terminal_work_calls t JOIN host_calls c USING(handle)
             JOIN executions x ON x.id=c.execution JOIN personal_devices d ON d.id=t.device
             LEFT JOIN agent_links l ON l.device=t.device LEFT JOIN work_nodes w ON w.id=t.work
             WHERE t.stage IN('sent','bound') AND t.settled=0 AND c.state IN('confirmed','failed','unknown')"
        );
        let commands: Vec<Remote> = sqlx::query(&sql)
            .fetch_all(store.readers())
            .await?
            .iter()
            .map(|row| Remote {
                handle: row.get("handle"),
                device: row.get("device"),
                bound: row.get("bound"),
                revoked: row.get("revoked"),
                connection: row.get("connection"),
                stop: row.get("stop"),
            })
            .collect();
        let known = |handle: &String| commands.iter().any(|c| c.handle == *handle);
        self.seen.retain(|handle, _| known(handle));
        self.stopped.retain(|handle, _| known(handle));
        self.starting.retain(|handle, _| known(handle));
        let mut failure = None;
        for command in commands.iter().filter(|c| !carried(&c.handle)) {
            if let Err(error) = self.follow(store, command).await {
                failure = Some(error);
            }
        }
        failure.map_or(Ok(()), Err)
    }

    async fn follow(&mut self, store: &Store, command: &Remote) -> Result<()> {
        let handle = command.handle.clone();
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
            return Ok(());
        };
        let mut db = store.readers().acquire().await?;
        let here = devices_api::online(connection)
            && credentials::device(&mut db, &command.device, Purpose::Connector)
                .await
                .is_ok();
        drop(db);
        if !here {
            return Ok(());
        }
        if !command.bound || self.seen.get(&command.handle) != Some(connection) {
            if !self.look(store, command).await? {
                return Ok(());
            }
            self.seen.insert(handle.clone(), connection.clone());
        }
        let Some(action) = &command.stop else {
            return Ok(());
        };
        if self.stopped.get(&command.handle) == Some(connection)
            || self.unmoved.contains(&command.handle)
        {
            return Ok(());
        }
        // The Connector answers a repeated request with the original receipt.
        let id = format!("worker-{action}:{handle}");
        let wire =
            json!({"resource":"terminal","action":action,"run_id":handle,"arguments":{"text":""}});
        let answer = device_link::ask(store, &command.device, id, wire, ANSWER).await?;
        // Until it takes the order or the command ends, it is asked again under the same request.
        let Answer::Said(said) = answer else {
            return Ok(());
        };
        if let Some(exit) = Exit::of(&handle, &said) {
            tell(store, Found::Ended(exit)).await?;
        } else if said.get("error").is_some_and(|error| !error.is_null()) {
            self.unmoved.insert(handle);
        } else if !matches!(
            said["status"].as_str(),
            None | Some("unknown" | "not_found")
        ) {
            self.stopped.insert(handle, connection.clone());
        }
        Ok(())
    }

    /// Ask the Connector's journal for the original request. Whether the command runs there.
    async fn look(&mut self, store: &Store, command: &Remote) -> Result<bool> {
        let (handle, device) = (command.handle.clone(), &command.device);
        let get = json!({"resource":"terminal","action":"get","run_id":handle,
            "arguments":{"operation_id":handle}});
        let Answer::Said(said) =
            device_link::ask(store, device, format!("{handle}:look"), get, ANSWER).await?
        else {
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
        // A Connector that tells how a command stands says `phase`; an older one is read by its words.
        let begun = match said["phase"].as_str() {
            Some(phase) => phase != "starting",
            None => said["reason"] != "original_dispatch_not_confirmed",
        };
        if !begun {
            let since = *self
                .starting
                .entry(handle.clone())
                .or_insert_with(Instant::now);
            if said.get("phase").is_none() && since.elapsed() > START {
                let (reason, settled) = ("start_not_confirmed", true);
                let lost = Found::Lost {
                    handle,
                    reason,
                    settled,
                };
                tell(store, lost).await?;
            }
            return Ok(false);
        }
        self.starting.remove(&handle);
        let mut reason = "original_request_not_found";
        if said["status"] != "not_found" {
            // An older journal alone does not say whether anything still owns the process.
            let read =
                json!({"resource":"terminal","action":"read","run_id":handle,"arguments":{}});
            let id = format!("{handle}:owner");
            let Answer::Said(said) = device_link::ask(store, device, id, read, ANSWER).await?
            else {
                return Ok(false);
            };
            if let Some(exit) = Exit::of(&handle, &said) {
                tell(store, Found::Ended(exit)).await?;
                return Ok(false);
            }
            let lost = match said["phase"].as_str() {
                Some(phase) => phase == "lost",
                None => said["status"] == "unknown",
            };
            if !lost && said["run_id"] == handle.as_str() && said["pending"] == true {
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
            if !lost {
                return Ok(false);
            }
            reason = "process_owner_lost";
        }
        if self.missing.out(&handle, None) {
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
