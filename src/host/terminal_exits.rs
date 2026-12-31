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
    terminal_work::{Exit, Found},
    write,
};
use crate::{Result, store::Store};
use serde_json::{Value, json};
use sqlx::Row;
use std::{collections::HashMap, time::Duration};

const POLL: Duration = Duration::from_secs(2);
const SLOWEST: Duration = Duration::from_secs(30);
/// Passes in a row that must miss a command before nothing is left to tell its outcome: one may still be on
/// its way when the first asks.
const MISSES: u8 = 3;
/// Passes between two looks at the commands whose exit the Manager is to report by itself.
const SWEEP: u32 = 30;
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

/// Commands that were looked for in vain, by their request.
#[derive(Default)]
struct Missing(HashMap<String, u8>);
impl Missing {
    /// Whether this miss is one too many.
    fn out(&mut self, handle: &str) -> bool {
        let misses = self.0.entry(handle.to_owned()).or_default();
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
    passes: u32,
    missing: Missing,
}
impl Environment {
    async fn pass(&mut self, store: &Store) -> Result<()> {
        if !devices_api::managed() {
            return Ok(());
        }
        let open: bool = sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM terminal_work_calls t JOIN host_calls c USING(handle) WHERE t.stage IS NOT NULL AND t.settled=0 AND t.device IS NULL AND c.state NOT IN('queued','not_dispatched'))")
            .fetch_one(store.readers())
            .await?;
        if !open {
            return Ok(());
        }
        // One refusal starves no other step.
        let looked = self.look(store).await;
        let stopped = stop(store).await;
        let acknowledged = acknowledge(store).await;
        let drained = self.drain(store).await;
        looked.and(stopped).and(acknowledged).and(drained)
    }

    /// Ask for each command without a known run, once its call is over, under its original request. Now and
    /// then the others are asked for too: a Manager that lost its records reports no exit.
    async fn look(&mut self, store: &Store) -> Result<()> {
        self.passes += 1;
        let sweep = self.passes.is_multiple_of(SWEEP);
        let commands: Vec<(String, bool)> = sqlx::query_as("SELECT t.handle,c.state='failed' AND t.run IS NULL FROM terminal_work_calls t JOIN host_calls c USING(handle) WHERE t.settled=0 AND t.device IS NULL AND c.state IN('confirmed','failed','unknown') AND (t.stage='sent' OR ? AND t.stage IN('bound','unknown'))")
            .bind(sweep)
            .fetch_all(store.readers())
            .await?;
        let (mut failure, mut again) = (None, false);
        for (handle, failed) in commands {
            let found = devices_api::rpc(
                "get_code_run_by_request",
                json!({"request_id":handle}),
                &handle,
            )
            .await?;
            let run = found["run_id"].as_str();
            let told = if let Some(exit) = Exit::of(&handle, &found) {
                end(store, exit).await
            } else if let Some(run) = run.filter(|_| found["pending"] == true) {
                self.missing.seen(&handle);
                let run = run.to_owned();
                tell(store, Found::Runs { handle, run }).await.map(|_| ())
            } else if found["error"] == "unknown_request" {
                if self.missing.out(&handle) {
                    let reason = "original_request_not_found";
                    // An error, and no run behind it: it was refused.
                    let found = if failed {
                        Found::Refused { handle }
                    } else {
                        Found::Lost { handle, reason }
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

    /// One page of the Manager's outbox. A record that is not this Host's stays there, and the next pass goes
    /// on behind it, back to the start after the last page.
    async fn drain(&mut self, store: &Store) -> Result<()> {
        let page = devices_api::rpc(
            "list_code_completions",
            json!({"after":self.after}),
            "completion-read",
        )
        .await?;
        let events = page["events"].as_array().ok_or("invalid completion page")?;
        let next = page["next_cursor"].as_i64().unwrap_or(0);
        let more = page["has_more"] == true;
        if more && next <= self.after {
            return Err("invalid completion cursor".into());
        }
        let mut failure = None;
        for event in events {
            if let Err(error) = receive(store, event).await {
                failure = Some(error);
            }
        }
        self.after = if more { next } else { 0 };
        failure.map_or(Ok(()), Err)
    }
}

async fn receive(store: &Store, event: &Value) -> Result<()> {
    let request = event["request_id"].as_str().ok_or("invalid completion")?;
    let Some(exit) = Exit::of(request, &event["result"]) else {
        return Ok(());
    };
    if event["run_id"] != exit.run.as_str() {
        return Err("completion of another run".into());
    }
    end(store, exit).await
}

/// Store an exit, then let the Manager forget it. One of a launch that is not this Host's stays there.
async fn end(store: &Store, exit: Exit) -> Result<()> {
    let (handle, run) = (exit.handle.clone(), exit.run.clone());
    if !tell(store, Found::Ended(exit)).await? {
        return Ok(());
    }
    release(store, handle, &run).await
}
async fn release(store: &Store, handle: String, run: &str) -> Result<()> {
    let acknowledged = devices_api::rpc(
        "ack_code_completion",
        json!({"run_id":run}),
        "completion-ack",
    )
    .await?;
    if acknowledged["acknowledged"] != true {
        return Err("completion was not acknowledged".into());
    }
    tell(store, Found::Settled { handle }).await?;
    Ok(())
}
/// Acknowledge the exits that are stored already: read by a call, or by a Host that stopped before this.
async fn acknowledge(store: &Store) -> Result<()> {
    let ended: Vec<(String, String)> = sqlx::query_as("SELECT handle,run FROM terminal_work_calls WHERE stage='ended' AND settled=0 AND device IS NULL")
        .fetch_all(store.readers())
        .await?;
    for (handle, run) in ended {
        release(store, handle, &run).await?;
    }
    Ok(())
}

/// Commands to stop with their Work: what one that failed or was cancelled left running, and what a finished
/// one asked to close. A command without a Work is nobody's to stop; one whose sources were forgotten is not
/// known any more.
const STOPPING: &str =
    "(w.status IN('failed','cancelled') OR (w.status='completed' AND t.finish='close'))
    AND NOT EXISTS(SELECT 1 FROM invalidated_sources i WHERE i.source=x.source
      OR i.source IN(SELECT event FROM main_dependencies WHERE execution=x.id)
      OR i.source IN(SELECT event FROM work_sources WHERE work=w.id))";

async fn stop(store: &Store) -> Result<()> {
    let sql = format!(
        "SELECT t.handle,t.run,CASE w.status WHEN 'completed' THEN 'close' ELSE 'cancel' END
         FROM terminal_work_calls t JOIN host_calls c USING(handle)
         JOIN executions x ON x.id=c.execution JOIN work_nodes w ON w.id=t.work
         WHERE t.stage='bound' AND t.device IS NULL AND {STOPPING}"
    );
    let commands: Vec<(String, String, String)> =
        sqlx::query_as(&sql).fetch_all(store.readers()).await?;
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
    missing: Missing,
    /// The connection on which a command was last seen running.
    seen: HashMap<String, String>,
    /// The connection on which it was last told to stop.
    stopped: HashMap<String, String>,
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
        let sql = format!(
            "SELECT t.handle,t.device,t.stage='bound' AS bound,d.revoked IS NOT NULL AS revoked,l.connection,
              CASE WHEN {STOPPING} THEN CASE w.status WHEN 'completed' THEN 'close' ELSE 'cancel' END END AS stop
             FROM terminal_work_calls t JOIN host_calls c USING(handle)
             JOIN executions x ON x.id=c.execution JOIN personal_devices d ON d.id=t.device
             LEFT JOIN agent_links l ON l.device=t.device LEFT JOIN work_nodes w ON w.id=t.work
             WHERE t.stage IN('sent','bound') AND c.state IN('confirmed','failed','unknown')"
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
        let mut failure = None;
        for command in &commands {
            if let Err(error) = self.follow(store, command).await {
                failure = Some(error);
            }
        }
        failure.map_or(Ok(()), Err)
    }

    async fn follow(&mut self, store: &Store, command: &Remote) -> Result<()> {
        let handle = command.handle.clone();
        if command.revoked {
            let reason = "device_authorization_ended";
            tell(store, Found::Lost { handle, reason }).await?;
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
        if self.stopped.get(&command.handle) == Some(connection) {
            return Ok(());
        }
        // The Connector answers a repeated request with the original receipt.
        let id = format!("worker-{action}:{handle}");
        let wire =
            json!({"resource":"terminal","action":action,"run_id":handle,"arguments":{"text":""}});
        let answer = device_link::ask(store, &command.device, id, wire, ANSWER).await?;
        if !matches!(answer, Answer::Unsent) {
            self.stopped.insert(handle.clone(), connection.clone());
        }
        if let Answer::Said(said) = answer
            && let Some(exit) = Exit::of(&handle, &said)
        {
            tell(store, Found::Ended(exit)).await?;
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
        let mut reason = "original_request_not_found";
        if said["status"] != "not_found" {
            // The journal alone does not say whether anything still owns the process.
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
            if said["run_id"] == handle.as_str()
                && said["pending"] == true
                && said["status"] != "unknown"
            {
                self.missing.seen(&handle);
                let run = handle.clone();
                tell(store, Found::Runs { handle, run }).await?;
                return Ok(true);
            }
            if said["status"] != "unknown" {
                return Ok(false);
            }
            reason = "process_owner_lost";
        }
        if self.missing.out(&handle) {
            tell(store, Found::Lost { handle, reason }).await?;
        }
        Ok(false)
    }
}
