//! The writer cases of upstream 4.2.1, with the same statements on the real SQLite driver. A held
//! statement is stopped inside the SQLite VM, so a cancellation lands while it executes. CORE-041
//! and CORE-043 run these by name.
use super::*;
use std::{
    ffi::{CStr, c_int, c_uint, c_void},
    sync::{Mutex, mpsc as blocking},
};

type Hold = (oneshot::Sender<()>, blocking::Receiver<()>);

/// Runs the SQL a label carries, one statement at a time, on the candidate's own connection.
struct Script {
    inner: SqliteDriver,
    hold_last: Option<Hold>,
    lose_commit_reply: bool,
}
impl Driver for Script {
    async fn info(&mut self) -> Result<Value> {
        self.inner.info().await
    }
    async fn begin(&mut self) -> Result<()> {
        self.inner.begin().await
    }
    async fn apply(&mut self, action: &Mutation) -> Result<Value> {
        let Mutation::SetLabel(script) = action else {
            return Err("only a script can run here".into());
        };
        let statements: Vec<&str> = script.split(';').collect();
        let mut rows = 0;
        for (n, statement) in statements.iter().enumerate() {
            if n + 1 == statements.len()
                && let Some(hold) = self.hold_last.take()
            {
                stop_inside(self.inner.connection(), hold).await;
            }
            rows = sqlx::query(statement)
                .fetch_all(self.inner.connection())
                .await?
                .len();
        }
        Ok(json!(rows))
    }
    async fn commit(&mut self) -> Result<()> {
        self.inner.commit().await?;
        if std::mem::take(&mut self.lose_commit_reply) {
            return Err("lost commit confirmation".into());
        }
        Ok(())
    }
    async fn rollback(&mut self) -> Result<()> {
        self.inner.rollback().await
    }
    async fn close(&mut self) -> Result<()> {
        self.inner.close().await
    }
    async fn reopen(&mut self) -> Result<()> {
        self.inner.reopen().await
    }
}

async fn stop_inside(db: &mut SqliteConnection, (entered, release): Hold) {
    let mut entered = Some(entered);
    db.lock_handle()
        .await
        .unwrap()
        .set_progress_handler(1, move || match entered.take() {
            Some(sender) => {
                let _ = sender.send(());
                release.recv_timeout(Duration::from_secs(10)).is_ok()
            }
            None => true,
        });
}

/// The hold itself, the signal that its statement runs, and the switch that lets it finish.
fn hold() -> (Hold, oneshot::Receiver<()>, blocking::Sender<()>) {
    let (entered, reached) = oneshot::channel();
    let (resume, release) = blocking::channel();
    ((entered, release), reached, resume)
}

async fn within<T>(operation: impl Future<Output = T>) -> T {
    tokio::time::timeout(Duration::from_secs(5), operation)
        .await
        .expect("bounded wait")
}

async fn scratch() -> (Temp, Script, SqlitePool) {
    let (temp, mut inner, pool) = fixture().await;
    sqlx::raw_sql(
        "CREATE TABLE t(x TEXT); CREATE TABLE receipts(x TEXT); INSERT INTO t VALUES('before');",
    )
    .execute(inner.connection())
    .await
    .unwrap();
    let driver = Script {
        inner,
        hold_last: None,
        lose_commit_reply: false,
    };
    (temp, driver, pool)
}

fn start(temp: &Temp, driver: impl Driver, pool: SqlitePool) -> Store {
    Store::start(
        driver,
        pool,
        &crate::config::Owner::acquire(&temp.0).unwrap(),
    )
}

fn sql(script: &str) -> Mutation {
    Mutation::SetLabel(script.into())
}

async fn values(store: &Store, table: &str) -> Vec<String> {
    sqlx::query_scalar(&format!("SELECT x FROM {table} ORDER BY rowid"))
        .fetch_all(store.readers())
        .await
        .unwrap()
}

/// A connection of another process's kind: it waits for no lock.
async fn outside(temp: &Temp) -> SqliteConnection {
    SqliteConnection::connect_with(&options(&temp.0).busy_timeout(Duration::ZERO))
        .await
        .unwrap()
}

async fn write_lock_free(db: &mut SqliteConnection) -> bool {
    if sqlx::query("BEGIN IMMEDIATE")
        .execute(&mut *db)
        .await
        .is_err()
    {
        return false;
    }
    sqlx::query("ROLLBACK").execute(db).await.unwrap();
    true
}

async fn checkpoint_busy(db: &mut SqliteConnection) -> bool {
    let (busy, _, _): (i64, i64, i64) = sqlx::query_as("PRAGMA wal_checkpoint(TRUNCATE)")
        .fetch_one(db)
        .await
        .unwrap();
    busy != 0
}

unsafe extern "C" fn record(
    _event: c_uint,
    seen: *mut c_void,
    _statement: *mut c_void,
    text: *mut c_void,
) -> c_int {
    // SAFETY: trace() registers a leaked list, and a statement event carries its NUL-ended text.
    let (seen, text) = unsafe {
        (
            &*seen.cast::<Mutex<Vec<String>>>(),
            CStr::from_ptr(text.cast()),
        )
    };
    seen.lock()
        .unwrap()
        .push(text.to_string_lossy().into_owned());
    0
}

/// Every statement SQLite starts on this connection from here on.
async fn trace(db: &mut SqliteConnection) -> &'static Mutex<Vec<String>> {
    let seen: &'static Mutex<Vec<String>> = Box::leak(Box::default());
    let mut handle = db.lock_handle().await.unwrap();
    // SAFETY: the handle is held exclusively here, and the list outlives every connection.
    let code = unsafe {
        libsqlite3_sys::sqlite3_trace_v2(
            handle.as_raw_handle().as_ptr(),
            1, // SQLITE_TRACE_STMT
            Some(record),
            std::ptr::from_ref(seen).cast_mut().cast(),
        )
    };
    assert_eq!(code, libsqlite3_sys::SQLITE_OK);
    seen
}

#[tokio::test]
async fn startup_check_reads_only_the_catalog() {
    let (_temp, mut driver, pool) = fixture().await;
    let seen = trace(driver.connection()).await;
    schema::verify(driver.connection()).await.unwrap();
    assert_eq!(
        *seen.lock().unwrap(),
        ["SELECT type,name FROM sqlite_schema WHERE type IN('table','trigger')"]
    );
    pool.close().await;
    driver.close().await.unwrap();
}

#[tokio::test]
async fn runtime_writer_enforces_foreign_keys() {
    let (temp, mut driver, pool) = scratch().await;
    assert_eq!(driver.info().await.unwrap()["foreign_keys"], 1);
    let store = start(&temp, driver, pool);
    let refused = store
        .write(sql(
            "INSERT INTO device_origins VALUES('device','missing-person')",
        ))
        .await
        .unwrap_err();
    assert!(
        refused
            .to_string()
            .contains("FOREIGN KEY constraint failed")
    );
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn queued_writers_wait_in_order_while_readers_continue() {
    let (temp, mut driver, pool) = scratch().await;
    let (held, reached, resume) = hold();
    driver.hold_last = Some(held);
    let store = start(&temp, driver, pool);
    let write = |value: &'static str| {
        let store = store.clone();
        tokio::spawn(async move {
            store
                .write(sql(&format!("INSERT INTO t VALUES('{value}')")))
                .await
        })
    };
    let first = write("1");
    within(reached).await.unwrap();
    let mut waiting = Vec::new();
    for value in ["2", "3", "4"] {
        waiting.push(write(value));
        // Still in the queue: the writer has taken none of them to its connection.
        within(async {
            while store.commands.max_capacity() - store.commands.capacity() != waiting.len() {
                tokio::task::yield_now().await;
            }
        })
        .await;
    }
    assert_eq!(values(&store, "t").await, ["before"]);
    let cancelled = waiting.remove(1);
    cancelled.abort();
    assert!(cancelled.await.unwrap_err().is_cancelled());
    resume.send(()).unwrap();
    within(first).await.unwrap().unwrap();
    for writer in waiting {
        within(writer).await.unwrap().unwrap();
    }
    assert_eq!(values(&store, "t").await, ["before", "1", "2", "4"]);
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn commit_hints_belong_to_the_root_commit() {
    let (temp, driver, pool) = scratch().await;
    let store = start(&temp, driver, pool);
    let mut hints = store.subscribe_commits();
    assert_eq!(values(&store, "t").await, ["before"]);
    assert!(hints.try_recv().is_err(), "a reader emits no hint");
    store
        .write(sql(
            "SAVEPOINT nested;INSERT INTO t VALUES('1');RELEASE nested;INSERT INTO missing VALUES(1)",
        ))
        .await
        .unwrap_err();
    assert!(hints.try_recv().is_err(), "a savepoint is no root commit");
    assert_eq!(values(&store, "t").await, ["before"]);
    store.write(sql("INSERT INTO t VALUES('2')")).await.unwrap();
    assert_eq!(hints.try_recv().unwrap(), 1);
    assert!(hints.try_recv().is_err());
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn busy_begin_keeps_the_driver_code_and_commits_nothing() {
    let (temp, mut driver, pool) = scratch().await;
    sqlx::query("PRAGMA busy_timeout=0")
        .execute(driver.inner.connection())
        .await
        .unwrap();
    let store = start(&temp, driver, pool);
    let mut other = outside(&temp).await;
    sqlx::query("BEGIN IMMEDIATE")
        .execute(&mut other)
        .await
        .unwrap();
    let refused = store
        .write(sql("INSERT INTO t VALUES('refused')"))
        .await
        .unwrap_err();
    // The driver's own error, with no unknown outcome added to it.
    let code = refused
        .downcast_ref::<sqlx::Error>()
        .and_then(|error| error.as_database_error())
        .and_then(|error| error.code());
    assert_eq!(code.as_deref(), Some("5"));
    sqlx::query("ROLLBACK").execute(&mut other).await.unwrap();
    store
        .write(sql("INSERT INTO t VALUES('retried')"))
        .await
        .unwrap();
    assert_eq!(values(&store, "t").await, ["before", "retried"]);
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn lost_commit_reply_is_unknown_and_never_replayed() {
    let (temp, mut driver, pool) = scratch().await;
    driver.lose_commit_reply = true;
    let store = start(&temp, driver, pool);
    let error = store
        .write(sql("INSERT INTO t VALUES('once')"))
        .await
        .unwrap_err();
    assert_eq!(
        error.to_string(),
        "lost commit confirmation; database outcome unknown"
    );
    assert_eq!(values(&store, "t").await, ["before", "once"]);
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn writes_reuse_one_connection_and_two_databases_do_not_queue() {
    let (temp, mut driver, pool) = scratch().await;
    let (other_temp, other_driver, other_pool) = scratch().await;
    let (held, reached, resume) = hold();
    driver.hold_last = Some(held);
    let store = start(&temp, driver, pool);
    let other = start(&other_temp, other_driver, other_pool);
    let caller = store.clone();
    let first = tokio::spawn(async move {
        caller
            .write(sql(
                "CREATE TEMP TABLE same_connection(x);INSERT INTO t VALUES('1')",
            ))
            .await
    });
    within(reached).await.unwrap();
    within(other.write(sql("INSERT INTO t VALUES('independent')")))
        .await
        .unwrap();
    assert_eq!(values(&store, "t").await, ["before"]);
    resume.send(()).unwrap();
    within(first).await.unwrap().unwrap();
    // A temporary table exists only on the connection that made it.
    store
        .write(sql(
            "INSERT INTO same_connection VALUES(1);INSERT INTO t VALUES('2')",
        ))
        .await
        .unwrap();
    assert_eq!(values(&store, "t").await, ["before", "1", "2"]);
    store.shutdown().await.unwrap();
    other.shutdown().await.unwrap();
}

#[tokio::test]
async fn unconfirmed_close_stops_admission_and_keeps_the_original_error() {
    let (temp, inner, pool) = fixture().await;
    let store = start(
        &temp,
        FaultDriver {
            inner,
            apply_gate: None,
            commit_gate: None,
            close_gate: None,
            fail_rollback: true,
            fail_close: true,
        },
        pool,
    );
    let error = store
        .write(Mutation::Invalid)
        .await
        .unwrap_err()
        .to_string();
    assert!(error.contains("deliberately_missing_table"));
    assert!(error.ends_with("; database outcome unknown"));
    assert!(!store.health().await.writer_accepting);
    let refused = store.write(sql("next")).await.unwrap_err();
    assert_eq!(refused.to_string(), "writer unavailable");
    assert!(store.shutdown().await.is_err());
}

#[tokio::test]
async fn cancelled_shutdown_waits_for_the_physical_close() {
    let (temp, inner, pool) = fixture().await;
    let close = Arc::new(Gate::default());
    let store = start(
        &temp,
        FaultDriver {
            inner,
            apply_gate: None,
            commit_gate: None,
            close_gate: Some(close.clone()),
            fail_rollback: false,
            fail_close: false,
        },
        pool,
    );
    let closing = tokio::spawn({
        let store = store.clone();
        async move { store.shutdown().await }
    });
    close.reached().await;
    closing.abort();
    closing.abort();
    assert!(closing.await.unwrap_err().is_cancelled());
    assert!(!store.health().await.writer_accepting);
    assert!(crate::config::Owner::acquire(&temp.0).is_err());
    close.release.notify_one();
    within(async {
        while crate::config::Owner::acquire(&temp.0).is_err() {
            tokio::task::yield_now().await;
        }
    })
    .await;
    let refused = store.write(sql("next")).await.unwrap_err();
    assert_eq!(refused.to_string(), "writer unavailable");
}

async fn leaves_no_transaction(statement: &str) {
    let (temp, mut driver, pool) = scratch().await;
    let (held, reached, resume) = hold();
    driver.hold_last = Some(held);
    let store = start(&temp, driver, pool);
    let caller = tokio::spawn({
        let store = store.clone();
        let script = format!("INSERT INTO t VALUES('cancelled');{statement}");
        async move { store.write(sql(&script)).await }
    });
    within(reached).await.unwrap();
    let mut other = outside(&temp).await;
    assert!(
        !write_lock_free(&mut other).await,
        "the held statement runs inside the write transaction"
    );
    caller.abort();
    assert!(caller.await.unwrap_err().is_cancelled());
    resume.send(()).unwrap();
    within(async {
        while !write_lock_free(&mut other).await {
            tokio::task::yield_now().await;
        }
    })
    .await;
    store
        .write(sql("INSERT INTO t VALUES('next')"))
        .await
        .unwrap();
    assert_eq!(values(&store, "t").await, ["before", "next"]);
    assert!(!checkpoint_busy(&mut other).await);
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn cancelled_select_in_writer_leaves_no_transaction() {
    leaves_no_transaction("SELECT x FROM t").await;
}

#[tokio::test]
async fn cancelled_insert_returning_leaves_no_transaction() {
    leaves_no_transaction("INSERT INTO t SELECT 'returned' RETURNING x").await;
}

#[tokio::test]
async fn cancelled_update_returning_leaves_no_transaction() {
    leaves_no_transaction("UPDATE t SET x='updated' RETURNING x").await;
}

#[tokio::test]
async fn cancelled_task_commits_its_own_stop_receipt() {
    let (temp, mut driver, pool) = scratch().await;
    let (held, reached, resume) = hold();
    driver.hold_last = Some(held);
    let store = start(&temp, driver, pool);
    let cancel = Arc::new(Notify::new());
    let dropped = Arc::new(Notify::new());
    let activation = tokio::spawn({
        let (store, cancel, dropped) = (store.clone(), cancel.clone(), dropped.clone());
        async move {
            tokio::select! {
                result = store.write(sql("INSERT INTO t VALUES('cancelled');SELECT x FROM t")) => {
                    panic!("the held statement answered: {result:?}")
                }
                () = cancel.notified() => {}
            }
            dropped.notify_one();
            store
                .write(sql("INSERT INTO receipts VALUES('stopped')"))
                .await
        }
    });
    within(reached).await.unwrap();
    cancel.notify_one();
    within(dropped.notified()).await;
    resume.send(()).unwrap();
    within(activation).await.unwrap().unwrap();
    assert_eq!(values(&store, "receipts").await, ["stopped"]);
    assert_eq!(values(&store, "t").await, ["before"]);
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn cancelled_reader_leaves_no_snapshot() {
    let (temp, driver, pool) = scratch().await;
    let (held, reached, resume) = hold();
    let store = start(&temp, driver, pool);
    let mut reader = store.readers().acquire().await.unwrap();
    stop_inside(&mut reader, held).await;
    let reading = tokio::spawn(async move {
        sqlx::query("SELECT x FROM t")
            .fetch_all(&mut *reader)
            .await
            .map(|rows| rows.len())
    });
    within(reached).await.unwrap();
    reading.abort();
    assert!(reading.await.unwrap_err().is_cancelled());
    resume.send(()).unwrap();
    store
        .write(sql("INSERT INTO t VALUES('after')"))
        .await
        .unwrap();
    let mut other = outside(&temp).await;
    within(async {
        while checkpoint_busy(&mut other).await {
            tokio::task::yield_now().await;
        }
    })
    .await;
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn commit_survives_closing_the_database() {
    let (temp, driver, pool) = scratch().await;
    let store = start(&temp, driver, pool);
    store
        .write(sql("INSERT INTO t VALUES('committed')"))
        .await
        .unwrap();
    store.shutdown().await.unwrap();
    let rows: Vec<String> = sqlx::query_scalar("SELECT x FROM t ORDER BY rowid")
        .fetch_all(&mut outside(&temp).await)
        .await
        .unwrap();
    assert_eq!(rows, ["before", "committed"]);
}

#[tokio::test]
async fn closing_an_idle_connection_executes_nothing() {
    let (temp, mut driver, pool) = scratch().await;
    let seen = trace(driver.inner.connection()).await;
    let store = start(&temp, driver, pool);
    store
        .write(sql("INSERT INTO t VALUES('committed')"))
        .await
        .unwrap();
    let committed = seen.lock().unwrap().len();
    store.shutdown().await.unwrap();
    let seen = seen.lock().unwrap();
    assert!(seen.iter().any(|statement| statement == "COMMIT"));
    assert_eq!(seen[committed..], [] as [String; 0]);
}
