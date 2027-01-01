mod admission;
mod upstream;
mod writer;

use super::*;
use std::sync::atomic::{AtomicU64, Ordering};
use tokio::sync::Notify;

static NEXT: AtomicU64 = AtomicU64::new(0);

struct Temp(std::path::PathBuf);
impl Temp {
    fn new() -> Self {
        loop {
            let path = std::env::temp_dir().join(format!(
                "yuki-rust-writer-{}-{}",
                std::process::id(),
                NEXT.fetch_add(1, Ordering::SeqCst)
            ));
            match std::fs::create_dir(&path) {
                Ok(()) => return Self(path),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                Err(e) => panic!("create private writer test directory: {e}"),
            }
        }
    }
}
impl Drop for Temp {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

#[derive(Default)]
struct Gate {
    entered: Notify,
    release: Notify,
}
impl Gate {
    async fn hold(&self) {
        self.entered.notify_one();
        self.release.notified().await;
    }
    async fn reached(&self) {
        tokio::time::timeout(std::time::Duration::from_secs(5), self.entered.notified())
            .await
            .unwrap();
    }
}

struct FaultDriver {
    inner: SqliteDriver,
    apply_gate: Option<Arc<Gate>>,
    commit_gate: Option<Arc<Gate>>,
    close_gate: Option<Arc<Gate>>,
    fail_rollback: bool,
    fail_close: bool,
}
impl Driver for FaultDriver {
    async fn info(&mut self) -> Result<Value> {
        Err("fault driver has no SQLite connection".into())
    }

    async fn begin(&mut self) -> Result<()> {
        self.inner.begin().await
    }
    async fn apply(&mut self, action: &Mutation) -> Result<serde_json::Value> {
        let result = self.inner.apply(action).await;
        if let Some(gate) = self.apply_gate.take() {
            gate.hold().await;
        }
        result
    }
    async fn commit(&mut self) -> Result<()> {
        if let Some(gate) = self.commit_gate.take() {
            gate.hold().await;
        }
        self.inner.commit().await
    }
    async fn rollback(&mut self) -> Result<()> {
        if self.fail_rollback {
            Err("injected rollback failure".into())
        } else {
            self.inner.rollback().await
        }
    }
    async fn close(&mut self) -> Result<()> {
        if let Some(gate) = self.close_gate.take() {
            gate.hold().await;
        }
        if self.fail_close {
            Err("injected unknown physical close".into())
        } else {
            self.inner.close().await
        }
    }
    async fn reopen(&mut self) -> Result<()> {
        self.inner.reopen().await
    }
}

async fn fixture() -> (Temp, SqliteDriver, SqlitePool) {
    let temp = Temp::new();
    bootstrap(&temp.0).await.unwrap();
    let driver = SqliteDriver::open(&temp.0).await.unwrap();
    let pool = read_pool(&temp.0).await.unwrap();
    (temp, driver, pool)
}

/// A new store with one private message and what memory was made of it, for tests that need more than this module sees.
pub(crate) struct Tea {
    driver: SqliteDriver,
    _temp: Temp,
}
impl Tea {
    pub(crate) async fn new() -> Self {
        let (_temp, mut driver, readers) = fixture().await;
        readers.close().await;
        seed_history_event(driver.connection()).await;
        seed_tea(driver.connection()).await;
        Self { driver, _temp }
    }
    pub(crate) fn conn(&mut self) -> &mut SqliteConnection {
        self.driver.connection()
    }
}

#[tokio::test]
async fn public_health_does_not_require_history_tables_or_provider_access() {
    use axum::extract::State;

    let (temp, driver, pool) = fixture().await;
    let owner = crate::config::Owner::acquire(&temp.0).unwrap();
    let mut store = Store::start(driver, pool, &owner);
    let config = serde_json::from_value(json!({
        "mode":"hybrid",
        "embedding":{"provider":"openai_compatible","model":"offline",
                     "base_url":"http://127.0.0.1:1/v1","dimensions":2}
    }))
    .unwrap();
    let vectors = crate::memory::embedding::start(&mut store, config)
        .await
        .unwrap()
        .unwrap();
    let control = crate::operator::domain::Service::open(&temp.0, None, "test", &[]).unwrap();
    control.worker("memory_vectors", true, Some(&vectors));
    store.control = Some(control);
    // The probe sees only the singleton operational metadata table. The
    // detailed vector, Work, Automation and Dream tables are all absent, and stay so.
    let mut probe = store.clone();
    probe.readers = SqlitePool::connect("sqlite::memory:").await.unwrap();
    probe.probes = probe.readers.clone();
    sqlx::query("CREATE TABLE core_meta(key TEXT PRIMARY KEY, value TEXT)")
        .execute(probe.probes())
        .await
        .unwrap();
    // A registration table that cannot be read fails the answer, as upstream's health has it.
    assert_eq!(
        crate::health(State(probe.clone())).await.unwrap_err(),
        axum::http::StatusCode::INTERNAL_SERVER_ERROR
    );
    for table in [
        "CREATE TABLE accounts(id TEXT,platform TEXT,native TEXT)",
        "CREATE TABLE assignments(id TEXT,account_id TEXT,kind TEXT,status TEXT,display_name TEXT)",
        "CREATE TABLE host_installations(platform TEXT,bot_stage TEXT,enabled INTEGER,online INTEGER)",
    ] {
        sqlx::query(table).execute(probe.probes()).await.unwrap();
    }
    assert!(crate::memory::embedding::status(&probe).await.is_err());
    let public = crate::health(State(probe.clone())).await.unwrap().0;
    assert_eq!(public["status"], "ok");
    assert_eq!(public["memory"], json!({"mode":"hybrid","degraded":false}));
    assert_eq!(
        public["memory_self_reflection"],
        json!({"enabled":false,"running":false})
    );
    probe.readers.close().await;
    let unavailable = crate::health(State(probe)).await.unwrap().0;
    assert_eq!(unavailable["database_read"], "unavailable");
    assert_eq!(unavailable["database_writer"], "accepting");
    assert_eq!(unavailable["status"], "degraded");
    vectors.abort();
    let _ = vectors.await;
    let stopped = crate::health(State(store.clone())).await.unwrap().0;
    assert_eq!(stopped["database"], "ok");
    assert_eq!(stopped["status"], "degraded");
    assert_eq!(stopped["memory"]["degraded"], true);
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn public_probes_finish_while_both_history_readers_are_blocked() {
    let (temp, mut driver, pool) = fixture().await;
    let owner = crate::config::Owner::acquire(&temp.0).unwrap();
    seed_history_event(driver.connection()).await;
    sqlx::raw_sql(
        "INSERT INTO accepted_sources VALUES(1);
         INSERT INTO executions(id,source,original_actor,state)
           VALUES('run',1,'00000000-0000-4000-8000-000000000088','running');
         INSERT INTO root_budgets(root,max_requests,max_units) VALUES('run',1,10);
         INSERT INTO budget_members VALUES('run','run');
         INSERT INTO activations VALUES('activation','run','{}');
         INSERT INTO model_requests(id,activation,ordinal,root,estimated_input,max_output,
            retry_unbilled,native_tools,request_json)
           VALUES('logical','activation',0,'run',1,1,0,0,'{}');
         INSERT INTO work_nodes(id,root,owner_execution,principal,entry,budget,profile,status,updated)
           VALUES('job','job','run','person','private','run','{}','active',1),
                 ('queue','queue','run','person','private','run','{}','queued',1),
                 ('old','old','run','person','private','run','{}','completed',1);
         INSERT INTO work_waits(id,work,execution,logical,operation,mode,generation,since_event,created,state)
           VALUES('wait','job','run','logical','operation','any',1,1,1,'armed');
         INSERT INTO schedules(owner,creator_execution,entry,status)
           VALUES('person','run','private','active'),('person','run','private','paused');
         INSERT INTO memory_facts(id,kind,person,visibility,fact_key,created_execution,status)
           VALUES('fact','person','00000000-0000-4000-8000-000000000088','subject','sample','run','active');
         INSERT INTO memory_conflict_flags VALUES('fact','original');
         INSERT INTO memory_dream_runs(id,snapshot,floor,mark,status,started_at,completed_at)
           VALUES('private-dream',0,0,0,'completed',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP);",
    )
    .execute(driver.connection())
    .await
    .unwrap();
    let store = Store::start(driver, pool, &owner);
    crate::operator::domain::assert_history_isolation(&store).await;
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn writer_lock_survives_canceled_shutdown_and_outstanding_reader() {
    let (temp, inner, pool) = fixture().await;
    let owner = crate::config::Owner::acquire(&temp.0).unwrap();
    let close = Arc::new(Gate::default());
    let driver = FaultDriver {
        inner,
        apply_gate: None,
        commit_gate: None,
        close_gate: Some(close.clone()),
        fail_rollback: false,
        fail_close: false,
    };
    let store = Store::start(driver, pool, &owner);
    store
        .write(Mutation::SetLabel("last".into()))
        .await
        .unwrap();
    let reader = store.readers().acquire().await.unwrap();
    let shutdown = tokio::spawn(async move { store.shutdown().await });
    close.reached().await;
    shutdown.abort();
    let _ = shutdown.await;
    drop(owner);
    assert!(crate::config::Owner::acquire(&temp.0).is_err());
    close.release.notify_one();
    tokio::task::yield_now().await;
    assert!(crate::config::Owner::acquire(&temp.0).is_err());
    drop(reader);
    let next = tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            if let Ok(owner) = crate::config::Owner::acquire(&temp.0) {
                break owner;
            }
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    let store = Store::open(&next).await.unwrap();
    assert_eq!(store.label().await.unwrap()["value"], "last");
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn failed_startup_releases_the_lock_after_cleanup() {
    let temp = Temp::new();
    let owner = crate::config::Owner::acquire(&temp.0).unwrap();
    assert!(Store::open(&owner).await.is_err());
    assert!(crate::config::Owner::acquire(&temp.0).is_err());
    drop(owner);
    let owner = crate::config::Owner::acquire(&temp.0).unwrap();
    bootstrap(&owner.data).await.unwrap();
    let store = Store::open(&owner).await.unwrap();
    drop(owner);
    assert!(crate::config::Owner::acquire(&temp.0).is_err());
    store.shutdown().await.unwrap();
    assert!(crate::config::Owner::acquire(&temp.0).is_ok());
}

#[tokio::test]
async fn r01_cancel_rollback_failure_keeps_writer_until_physical_close() {
    let (temp, inner, pool) = fixture().await;
    let owner = crate::config::Owner::acquire(&temp.0).unwrap();
    let apply = Arc::new(Gate::default());
    let close = Arc::new(Gate::default());
    let driver = FaultDriver {
        inner,
        apply_gate: Some(apply.clone()),
        commit_gate: None,
        close_gate: Some(close.clone()),
        fail_rollback: true,
        fail_close: false,
    };
    let store = Store::start(driver, pool, &owner);
    let mut hints = store.signals.hints.subscribe();
    let caller_store = store.clone();
    let caller = tokio::spawn(async move {
        caller_store
            .write(Mutation::SetLabel("must rollback".into()))
            .await
    });
    apply.reached().await;
    caller.abort();
    assert!(caller.await.unwrap_err().is_cancelled());
    apply.release.notify_one();
    close.reached().await;
    let health = store.health().await;
    assert!(
        health.reader_ok,
        "a working reader does not certify writer cleanup"
    );
    assert!(!health.writer_accepting);
    assert!(
        store
            .write(Mutation::SetLabel("too early".into()))
            .await
            .is_err()
    );
    assert!(hints.try_recv().is_err());
    close.release.notify_one();
    tokio::time::timeout(std::time::Duration::from_secs(5), async {
        while !store.signals.accepting.load(Ordering::SeqCst) {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    assert!(store.label().await.unwrap().is_null());
    store
        .write(Mutation::SetLabel("next writer".into()))
        .await
        .unwrap();
    assert_eq!(hints.recv().await.unwrap(), 1);
    assert!(hints.try_recv().is_err());
    assert_eq!(store.health().await.commits, 1);
    store.shutdown().await.unwrap();
}

#[tokio::test]
async fn r01_unknown_close_stops_new_writers_while_reader_works() {
    let (temp, inner, pool) = fixture().await;
    let owner = crate::config::Owner::acquire(&temp.0).unwrap();
    let store = Store::start(
        FaultDriver {
            inner,
            apply_gate: None,
            commit_gate: None,
            close_gate: None,
            fail_rollback: true,
            fail_close: true,
        },
        pool,
        &owner,
    );
    assert!(store.write(Mutation::Invalid).await.is_err());
    let health = store.health().await;
    assert!(health.reader_ok);
    assert!(!health.writer_accepting);
    let public = crate::health(axum::extract::State(store.clone()))
        .await
        .unwrap()
        .0;
    assert_eq!(public["database_read"], "ok");
    assert_eq!(public["database_writer"], "stopped");
    assert_eq!(public["status"], "degraded");
    assert!(
        store
            .write(Mutation::SetLabel("forbidden".into()))
            .await
            .is_err()
    );
    assert_eq!(health.commits, 0);
    assert!(store.shutdown().await.is_err());
}

#[tokio::test]
async fn root_commit_hints_exclude_savepoint_release_and_rollback() {
    let (temp, inner, pool) = fixture().await;
    let owner = crate::config::Owner::acquire(&temp.0).unwrap();
    let commit = Arc::new(Gate::default());
    let store = Store::start(
        FaultDriver {
            inner,
            apply_gate: None,
            commit_gate: Some(commit.clone()),
            close_gate: None,
            fail_rollback: false,
            fail_close: false,
        },
        pool,
        &owner,
    );
    let mut hints = store.signals.hints.subscribe();
    let caller_store = store.clone();
    let caller = tokio::spawn(async move {
        caller_store
            .write(Mutation::SetLabel("committed".into()))
            .await
    });
    commit.reached().await;
    assert!(
        hints.try_recv().is_err(),
        "savepoint release is not a root commit"
    );
    assert!(store.label().await.unwrap().is_null());
    commit.release.notify_one();
    caller.await.unwrap().unwrap();
    assert_eq!(hints.recv().await.unwrap(), 1);
    assert!(
        !store.signals.active.load(Ordering::SeqCst),
        "hint follows writer release"
    );
    assert!(store.write(Mutation::Invalid).await.is_err());
    assert!(hints.try_recv().is_err(), "rollback emits no commit hint");
    assert_eq!(store.label().await.unwrap()["value"], "committed");
    store.shutdown().await.unwrap();
}

pub(crate) async fn commit_barrier(phase: &str) {
    if std::env::var("YUKI_WRITER_TEST_PHASE").as_deref() == Ok(phase) {
        std::fs::write(std::env::var_os("YUKI_WRITER_TEST_MARKER").unwrap(), phase).unwrap();
        tokio::time::sleep(Duration::from_secs(30)).await;
        panic!("parent failed to terminate child at {phase} commit");
    }
}

#[tokio::test]
#[ignore = "launched and killed in both phases by the CORE-008 case"]
async fn ingress_crash_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    let owner = crate::config::Owner::acquire(&data).unwrap();
    let store = Store::open(&owner).await.unwrap();
    let frame = serde_json::from_str(&std::env::var("YUKI_INGRESS_TEST_FRAME").unwrap()).unwrap();
    crate::ingress::admit::record(&store, frame, true)
        .await
        .unwrap();
    panic!("an ACK was returned before the parent killed the child");
}

#[tokio::test]
#[ignore = "launched under the CORE-010 crash harness"]
async fn effect_crash_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    let owner = crate::config::Owner::acquire(&data).unwrap();
    let store = Store::open(&owner).await.unwrap();
    let command = serde_json::from_str(&std::env::var("YUKI_EFFECT_TEST_ACTION").unwrap()).unwrap();
    crate::runtime::effects::invoke(&store, command)
        .await
        .unwrap();
    panic!("receipt returned before simulated reply loss");
}

#[tokio::test]
#[ignore = "launched under the CORE-052 crash harness"]
async fn privacy_crash_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    let owner = crate::config::Owner::acquire(&data).unwrap();
    let store = Store::open(&owner).await.unwrap();
    let command = serde_json::from_str(&std::env::var("YUKI_ERASE_TEST").unwrap()).unwrap();
    crate::privacy::invoke(&store, command).await.unwrap();
    panic!("receipt returned before simulated reply loss");
}

#[tokio::test]
#[ignore = "launched under the CORE-013 crash harness"]
async fn social_crash_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    let owner = crate::config::Owner::acquire(&data).unwrap();
    let store = Store::open(&owner).await.unwrap();
    let [exec, id, actor]: [String; 3] =
        serde_json::from_str(&std::env::var("YUKI_SOCIAL_TEST").unwrap()).unwrap();
    store
        .write(Mutation::Social(Box::new(crate::social::Change::Next(
            exec,
            id,
            actor,
            None,
            crate::social::split::Limits::default(),
        ))))
        .await
        .unwrap();
    panic!("receipt returned before simulated reply loss");
}

#[tokio::test]
#[ignore = "launched and killed after the CORE-013 original recall writer claim"]
async fn model_recall_crash_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    let owner = crate::config::Owner::acquire(&data).unwrap();
    let store = Store::open(&owner).await.unwrap();
    let [exec, actor, op, stage]: [String; 4] =
        serde_json::from_str(&std::env::var("YUKI_MODEL_RECALL_TEST").unwrap()).unwrap();
    store
        .write(Mutation::Social(Box::new(
            crate::social::Change::ModelRecall(exec, actor, op, stage, 1),
        )))
        .await
        .unwrap();
    panic!("claim returned before simulated reply loss");
}

async fn seed_history_event(conn: &mut SqliteConnection) {
    sqlx::raw_sql("INSERT INTO persons(id) VALUES('00000000-0000-4000-8000-000000000088');
      INSERT INTO accounts VALUES('a','qq','history','1'),('b','qq','history','2');
      INSERT INTO assignments(id,account_id,original_person,kind,status,first_observed) VALUES('human','a','00000000-0000-4000-8000-000000000088','person','active',1),('self','b',NULL,'self','active',1);
      INSERT INTO entries(id,scope,actor_stage,bot_stage) VALUES('private','private','human','self');
      INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions) VALUES(1,'scope','key','private','a','00000000-0000-4000-8000-000000000088','human','self',1,'{\"kind\":\"message\",\"text\":\"canary\"}','[]');")
      .execute(conn).await.unwrap();
}

#[tokio::test]
async fn history_drops_projection_prepared_before_source_erasure() {
    let (_temp, mut driver, readers) = fixture().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    let id: i64 = sqlx::query_scalar("SELECT id FROM history_items WHERE source_event=1")
        .fetch_one(&mut *conn)
        .await
        .unwrap();
    let pending = crate::history::index::Prepared {
        id,
        revision: 1,
        fields: vec![],
        terms: "private-index-canary".into(),
    };
    crate::privacy::apply(
        conn,
        &crate::privacy::Action::Erase {
            key: "forget".into(),
            person: "00000000-0000-4000-8000-000000000088".into(),
            sources: "[1]".into(),
        },
    )
    .await
    .unwrap();
    let replay = crate::history::index::publish(conn, &pending)
        .await
        .unwrap();
    assert_eq!(replay["published"], false);
    let rows: i64 = sqlx::query_scalar("SELECT count(*) FROM history_fts")
        .fetch_one(&readers)
        .await
        .unwrap();
    assert_eq!(rows, 0);
}

#[tokio::test]
async fn tool_output_rechecks_revocation_after_decode_and_short_state_expires() {
    let (_temp, mut driver, readers) = fixture().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    let actor = "00000000-0000-4000-8000-000000000088";
    sqlx::raw_sql("INSERT INTO accepted_sources VALUES(1);
      INSERT INTO executions(id,source,original_actor,state,work_id) VALUES('run',1,'00000000-0000-4000-8000-000000000088','running','work-15');
      INSERT INTO operations(namespace,operation_id,action,target,payload,state,result) VALUES
      ('run','producer','external','complete','{}','confirmed','{}'),
      ('run','reader','external','read_result','{\"handle\":\"id\"}','intent',NULL);
      INSERT INTO tool_artifacts VALUES('id','v','run','producer','{\"result\":\"private-material\"}');")
      .execute(&mut *conn).await.unwrap();
    use sha2::{Digest, Sha256};
    let raw: String = sqlx::query_scalar("SELECT body FROM tool_artifacts WHERE handle='id'")
        .fetch_one(&mut *conn)
        .await
        .unwrap();
    let hash = format!("{:x}", Sha256::digest(raw.as_bytes()));
    sqlx::query("UPDATE tool_artifacts SET version=? WHERE handle='id'")
        .bind(&hash)
        .execute(&mut *conn)
        .await
        .unwrap();
    sqlx::query("UPDATE operations SET payload=? WHERE operation_id='reader'")
        .bind(r#"{"handle":"id","path":["result"]}"#)
        .execute(&mut *conn)
        .await
        .unwrap();
    let args = json!({"handle":"id","path":["result"]});
    let original = crate::tools::results::load(conn, "run", actor, &args)
        .await
        .unwrap();
    let decoded = original.page(&args, 8000).unwrap();
    assert_eq!(decoded["value"], "private-material");
    assert_eq!(original.hash, hash);
    sqlx::query("INSERT INTO operations(namespace,operation_id,action,target,payload,state) SELECT namespace,'replaced-reader',action,target,payload,'intent' FROM operations WHERE operation_id='reader'").execute(&mut *conn).await.unwrap();
    sqlx::query("UPDATE tool_artifacts SET version='replacement' WHERE handle='id'")
        .execute(&mut *conn)
        .await
        .unwrap();
    assert!(
        crate::tools::results::load(conn, "run", actor, &args)
            .await
            .is_err(),
        "stored bytes must match their recorded digest"
    );
    let refused = crate::tools::finish_guarded(
        conn,
        "run",
        actor,
        "replaced-reader",
        Ok(decoded.clone()),
        Some(&original.hash),
    )
    .await
    .unwrap();
    assert_eq!(
        refused["state"], "failed",
        "a replacement after decode cannot publish the earlier bytes"
    );
    sqlx::query("UPDATE tool_artifacts SET version=? WHERE handle='id'")
        .bind(&hash)
        .execute(&mut *conn)
        .await
        .unwrap();
    crate::tools::transient::update(
        conn,
        "run",
        &crate::tools::transient::Note {
            slot: 1,
            text: "short".into(),
        },
        100,
    )
    .await
    .unwrap();
    assert_eq!(
        crate::tools::transient::live(conn, "run", 86499)
            .await
            .unwrap()[0]["expires_at"],
        86500
    );
    assert!(
        crate::tools::transient::live(conn, "run", 86500)
            .await
            .unwrap()
            .is_empty()
    );
    let work: String = sqlx::query_scalar("SELECT work_id FROM executions WHERE id='run'")
        .fetch_one(&mut *conn)
        .await
        .unwrap();
    assert_eq!(work, "work-15");
    crate::privacy::apply(
        conn,
        &crate::privacy::Action::Erase {
            key: "after-read".into(),
            person: actor.into(),
            sources: "[1]".into(),
        },
    )
    .await
    .unwrap();
    assert!(
        crate::tools::finish_guarded(
            conn,
            "run",
            actor,
            "reader",
            Ok(decoded),
            Some(&original.hash)
        )
        .await
        .is_err()
    );
    let (state,raw):(String,Option<String>)=sqlx::query_as("SELECT state,body FROM operations JOIN tool_artifacts ON operation=operation_id AND execution=namespace WHERE operation_id='producer'").fetch_one(&mut *conn).await.unwrap();
    assert_eq!(state, "confirmed");
    assert!(raw.is_none());
    assert_eq!(
        sqlx::query_scalar::<_, String>("SELECT text FROM short_state")
            .fetch_one(&mut *conn)
            .await
            .unwrap(),
        ""
    );
    readers.close().await;
}

#[tokio::test]
async fn queued_host_part_survives_process_exit_as_proven_unsent() {
    use crate::host::{Change, Install, calls, domain};
    let (_temp, mut driver, readers) = fixture().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    sqlx::raw_sql("INSERT INTO accepted_sources VALUES(1);
       INSERT INTO executions(id,source,original_actor,state) VALUES('run',1,'00000000-0000-4000-8000-000000000088','running')").execute(&mut *conn).await.unwrap();
    let install = Install {
        bundled: false,
        external_search: None,
        gateway_media: None,
        notifications: None,
        enabled: true,
        configuration: None,
        sessions: None,
        maintenance: None,
        participation: None,
        aux_routes: Default::default(),
        erasure_args: None,
        id: "fixture".into(),
        namespace: "history".into(),
        program: std::env::current_exe().unwrap(),
        args: vec![],
        env: vec![],
        platform: Some("qq".into()),
        bot_stage: Some("self".into()),
        grants: ["gateway.send".into()].into(),
        commands: Default::default(),
        tools: vec![],
    };
    let r = calls::Request {
        vision: false,
        plugin: install.id.clone(),
        revision: install.revision().unwrap(),
        execution: "run".into(),
        operation: "op".into(),
        method: "gateway.plan_send".into(),
        name: "plan".into(),
        parent: None,
        ordinal: None,
        args: json!({}),
    };
    let declaration = crate::memory::scope::hash(&serde_json::to_value(&install).unwrap());
    domain::apply(conn, &Change::Configure(vec![install], vec![]))
        .await
        .unwrap();
    let g = domain::apply(
        conn,
        &Change::Start("fixture".into(), false, declaration.clone()),
    )
    .await
    .unwrap()
    .as_str()
    .unwrap()
    .to_owned();
    domain::apply(conn, &Change::Online("fixture".into(), g.clone()))
        .await
        .unwrap();
    assert!(
        domain::active(conn, "fixture", &g, "gateway.send")
            .await
            .is_ok()
    );
    sqlx::query("INSERT INTO host_cleanup_generations VALUES('fixture',?)")
        .bind(&g)
        .execute(&mut *conn)
        .await
        .unwrap();
    assert!(
        domain::active(conn, "fixture", &g, "gateway.send")
            .await
            .is_err(),
        "raw business methods must remain denied in a cleanup-only generation, even after the last ACK"
    );
    sqlx::query("DELETE FROM host_cleanup_generations WHERE plugin='fixture'")
        .execute(&mut *conn)
        .await
        .unwrap();
    let original = calls::apply(conn, &calls::Change::Open(r.clone()))
        .await
        .unwrap();
    domain::apply(conn, &Change::Close("fixture".into(), g))
        .await
        .unwrap();
    let (host,effect):(String,String)=sqlx::query_as("SELECT c.state,o.state FROM host_calls c JOIN operations o ON c.execution=o.namespace AND c.operation=o.operation_id").fetch_one(&mut *conn).await.unwrap();
    assert_eq!(
        (host.as_str(), effect.as_str()),
        ("not_dispatched", "intent")
    );
    let new_gen = domain::apply(
        conn,
        &Change::Start("fixture".into(), false, declaration.clone()),
    )
    .await
    .unwrap()
    .as_str()
    .unwrap()
    .to_owned();
    domain::apply(conn, &Change::Online("fixture".into(), new_gen))
        .await
        .unwrap();
    let next = calls::apply(conn, &calls::Change::Open(r)).await.unwrap();
    assert_eq!(original["handle"], next["handle"]);
    assert_ne!(original["generation"], next["generation"]);
    let h = next["handle"].as_str().unwrap().to_owned();
    let g = next["generation"].as_str().unwrap().to_owned();
    calls::apply(
        conn,
        &calls::Change::Dispatch {
            handle: h.clone(),
            plugin: "fixture".into(),
            generation: g.clone(),
        },
    )
    .await
    .unwrap();
    domain::apply(conn, &Change::Close("fixture".into(), g.clone()))
        .await
        .unwrap();
    let late = calls::apply(
        conn,
        &calls::Change::Settle {
            handle: h.clone(),
            plugin: "fixture".into(),
            generation: g,
            body: json!({"parts":[{"text":"private"}]}),
            error: false,
        },
    )
    .await
    .unwrap();
    assert_eq!(late["state"], "unknown");
    assert_eq!(late["observed_state"], "confirmed");
    let raw: Option<String> =
        sqlx::query_scalar("SELECT body FROM host_late_receipts WHERE handle=?")
            .bind(h)
            .fetch_one(&mut *conn)
            .await
            .unwrap();
    assert!(raw.is_none());
    readers.close().await;
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "launched and killed by the CORE-016 physical delivery harness"]
async fn work_delivery_crash_child() {
    run_owner_child().await;
}
#[tokio::test]
#[ignore]
async fn schedule_crash_child() {
    run_owner_child().await;
}
async fn run_owner_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    crate::execute(crate::Args {
        plugin_base_1: false,
        data: Some(data),
        command: crate::Action::Run,
    })
    .await
    .unwrap();
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "CORE-022 kills the original owner after a durable compact response"]
async fn compact_crash_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    crate::execute(crate::Args {
        plugin_base_1: false,
        data: Some(data),
        command: crate::Action::Run,
    })
    .await
    .unwrap();
}

#[tokio::test]
#[ignore = "launched and killed after the original extraction response commits"]
async fn extract_crash_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    crate::execute(crate::Args {
        plugin_base_1: false,
        data: Some(data),
        command: crate::Action::Run,
    })
    .await
    .unwrap();
}

#[tokio::test]
#[ignore = "CORE-048 kills the original two-phase file operation"]
async fn profile_crash_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    let owner = crate::config::Owner::acquire(&data).unwrap();
    let config = crate::config::Config::read(&data).unwrap();
    let mut store = Store::open(&owner).await.unwrap();
    store.profile_files = Some(
        crate::model::profile_store::Service::open(
            &data,
            config.model_profiles_file.as_ref().unwrap(),
            config.operator_registry_file.as_deref(),
            config.main.unwrap(),
        )
        .unwrap(),
    );
    crate::model::profile_store::invoke(&store, crate::model::profile_store::Request::Start)
        .await
        .unwrap();
    let body = serde_json::from_str(&std::env::var("YUKI_PROFILE_TEST_BODY").unwrap()).unwrap();
    let authority = match std::env::var("YUKI_PROFILE_TEST_TOKEN") {
        Ok(token) => crate::operator::config::Authority::Bearer(
            crate::host::personal::credentials::hash(&token),
        ),
        Err(_) => crate::operator::config::Authority::Os,
    };
    crate::model::profile_store::save(&store, authority, body)
        .await
        .unwrap();
    panic!("parent failed to kill the original configuration operation");
}

#[tokio::test]
#[ignore = "parent process kills this child at a real file commit boundary"]
async fn soul_crash_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    let owner = crate::config::Owner::acquire(&data).unwrap();
    let mut store = Store::open(&owner).await.unwrap();
    store.control = Some(crate::operator::domain::Service::open(&data, None, "Yuki", &[]).unwrap());
    crate::operator::domain::invoke(&store, crate::operator::domain::Request::Start)
        .await
        .unwrap();
    let body = serde_json::from_str(&std::env::var("YUKI_SOUL_TEST_BODY").unwrap()).unwrap();
    crate::operator::domain::save(
        &store,
        crate::operator::config::Authority::Os,
        "character.soul.save".into(),
        body,
    )
    .await
    .unwrap();
    panic!("parent failed to terminate original SOUL save");
}

#[tokio::test]
#[ignore = "parent kills a committed lifecycle intent before process launch"]
async fn plugin_management_crash_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    let owner = crate::config::Owner::acquire(&data).unwrap();
    let mut store = Store::open(&owner).await.unwrap();
    store.control = Some(crate::operator::domain::Service::open(&data, None, "Yuki", &[]).unwrap());
    let body = serde_json::from_str(&std::env::var("YUKI_PLUGIN_TEST_BODY").unwrap()).unwrap();
    crate::operator::domain::save(
        &store,
        crate::operator::config::Authority::Os,
        "plugin.enable".into(),
        body,
    )
    .await
    .unwrap();
    panic!("parent failed to terminate the pending lifecycle command");
}

#[tokio::test]
#[ignore = "parent kills a committed discovery before runtime inventory refresh"]
async fn plugin_discovery_crash_child() {
    let data = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    let owner = crate::config::Owner::acquire(&data).unwrap();
    let mut store = Store::open(&owner).await.unwrap();
    store.control = Some(crate::operator::domain::Service::open(&data, None, "Yuki", &[]).unwrap());
    let installs = crate::config::Config::read(&data).unwrap().plugins;
    let body = serde_json::from_str(&std::env::var("YUKI_PLUGIN_TEST_BODY").unwrap()).unwrap();
    crate::operator::domain::invoke(
        &store,
        crate::operator::domain::Request::Discover(
            crate::operator::config::Authority::Os,
            body,
            installs,
        ),
    )
    .await
    .unwrap();
    commit_barrier("plugin-discovery-committed").await;
    panic!("parent failed to terminate the committed discovery");
}

#[tokio::test]
async fn control_failure_rolls_back_partial_mutation_but_commits_original_receipt() {
    use crate::operator::{config::Actor, domain::receipts};
    let (_temp, mut driver, readers) = fixture().await;
    let actor = Actor {
        namespace: "operator:00000000-0000-4000-8000-000000000037".into(),
        source_person: None,
    };
    let body = json!({"request_id":"00000000-0000-4000-8000-000000000038","expected_revision":1,"id":"fixture"});
    driver.begin().await.unwrap();
    assert!(
        receipts::begin(driver.connection(), &actor, "person.rename", &body)
            .await
            .unwrap()
            .is_none()
    );
    sqlx::query("INSERT INTO core_meta(key,value) VALUES('partial-control-mutation','true')")
        .execute(driver.connection())
        .await
        .unwrap();
    let output = receipts::finish(
        driver.connection(),
        &actor,
        "person.rename",
        &body,
        Err("version_conflict".into()),
    )
    .await
    .unwrap();
    assert!(receipts::outcome(output).is_err());
    driver.commit().await.unwrap();
    assert_eq!(
        sqlx::query_scalar::<_, i64>(
            "SELECT count(*) FROM core_meta WHERE key='partial-control-mutation'"
        )
        .fetch_one(&readers)
        .await
        .unwrap(),
        0
    );
    let saved: String =
        sqlx::query_scalar("SELECT value FROM core_meta WHERE key LIKE 'control-receipt:%'")
            .fetch_one(&readers)
            .await
            .unwrap();
    let record: Value = serde_json::from_str(&saved).unwrap();
    assert_eq!(record["status"], "failed");
    assert_eq!(record["error_category"], "version_conflict");
    driver.begin().await.unwrap();
    let replay = receipts::begin(driver.connection(), &actor, "person.rename", &body)
        .await
        .unwrap()
        .unwrap();
    assert!(receipts::outcome(replay).is_err());
    driver.commit().await.unwrap();
    assert_eq!(
        sqlx::query_scalar::<_, String>(
            "SELECT value FROM core_meta WHERE key LIKE 'control-receipt:%'"
        )
        .fetch_one(&readers)
        .await
        .unwrap(),
        saved
    );
}

/// A command for the plugin `game`, sent in a group whose space is spelled `space`; the plugin is
/// online and the command queued for it. Returns the request its observer would make and the
/// plugin's generation.
async fn queued_command(
    conn: &mut SqliteConnection,
    space: &str,
) -> (crate::host::calls::Request, String) {
    use crate::host::{Change, Install, calls, domain};
    seed_history_event(conn).await;
    sqlx::query("INSERT INTO entries(id,scope,space) VALUES('group','group',?)")
        .bind(space)
        .execute(&mut *conn)
        .await
        .unwrap();
    sqlx::raw_sql("INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
         VALUES(2,'scope','command','group','a','00000000-0000-4000-8000-000000000088','human','self',2,'{\"kind\":\"message\",\"text\":\"/game go\"}','[]');
       INSERT INTO accepted_sources VALUES(2);
       INSERT INTO executions(id,source,original_actor,state) VALUES('command',2,'00000000-0000-4000-8000-000000000088','running')")
        .execute(&mut *conn).await.unwrap();
    let install = Install {
        bundled: false,
        external_search: None,
        gateway_media: None,
        notifications: None,
        enabled: true,
        configuration: None,
        sessions: None,
        maintenance: None,
        participation: None,
        aux_routes: Default::default(),
        erasure_args: None,
        id: "game".into(),
        namespace: "game.fixture".into(),
        program: std::env::current_exe().unwrap(),
        args: vec![],
        env: vec![],
        platform: None,
        bot_stage: None,
        grants: ["command.invoke".into(), "forget.owner".into()].into(),
        commands: ["/game".into()].into(),
        tools: vec![],
    };
    let request = calls::Request {
        vision: false,
        plugin: install.id.clone(),
        revision: install.revision().unwrap(),
        execution: "command".into(),
        operation: "command:2".into(),
        method: "command.invoke".into(),
        name: "/game".into(),
        parent: None,
        ordinal: None,
        args: json!({"text":"/game go"}),
    };
    let declaration = crate::memory::scope::hash(&serde_json::to_value(&install).unwrap());
    domain::apply(conn, &Change::Configure(vec![install], vec![]))
        .await
        .unwrap();
    let generation = domain::apply(conn, &Change::Start("game".into(), false, declaration))
        .await
        .unwrap()
        .as_str()
        .unwrap()
        .to_owned();
    domain::apply(conn, &Change::Online("game".into(), generation.clone()))
        .await
        .unwrap();
    sqlx::query("INSERT INTO host_command_events(event,plugin,path,execution,generation,state) VALUES(2,'game','/game','command',?,'queued')")
        .bind(&generation)
        .execute(&mut *conn)
        .await
        .unwrap();
    (request, generation)
}

/// PLUGIN_SYSTEM_ENABLED=false runs no added plugin, and the start after it finds each as it was.
#[tokio::test]
async fn plugins_the_switch_keeps_off_come_back_as_they_were() {
    use crate::host::{Change, Install, domain};
    async fn enabled(conn: &mut SqliteConnection) -> Vec<(String, bool)> {
        sqlx::query_as("SELECT plugin,enabled FROM host_installations ORDER BY plugin")
            .fetch_all(conn)
            .await
            .unwrap()
    }
    let (_temp, mut driver, _readers) = fixture().await;
    let conn = driver.connection();
    let installs: Vec<Install> = ["kept", "stopped"]
        .iter()
        .map(|id| {
            serde_json::from_value(json!({
                "id": id, "namespace": id, "program": std::env::current_exe().unwrap(),
                "args": [], "grants": [], "tools": []
            }))
            .unwrap()
        })
        .collect();
    let off = vec!["kept".to_owned(), "stopped".to_owned()];
    let before = vec![("kept".to_owned(), true), ("stopped".to_owned(), false)];
    let none = vec![("kept".to_owned(), false), ("stopped".to_owned(), false)];
    let on = Change::Configure(installs.clone(), vec![]);
    domain::apply(conn, &on).await.unwrap();
    domain::apply(conn, &Change::Enable("stopped".into(), false))
        .await
        .unwrap();
    // Two starts without the plugins forget no more than one does.
    for _ in 0..2 {
        domain::apply(conn, &Change::Configure(vec![], off.clone()))
            .await
            .unwrap();
        assert_eq!(enabled(conn).await, none);
    }
    domain::apply(conn, &on).await.unwrap();
    assert_eq!(enabled(conn).await, before);
    // One that was taken out of the configuration is not remembered.
    for change in [
        Change::Configure(vec![], off),
        Change::Configure(vec![], vec![]),
        on,
    ] {
        domain::apply(conn, &change).await.unwrap();
    }
    assert_eq!(enabled(conn).await, none);
}

/// Upstream: _bootstrap_pending_plugins (deployment_setup/service.py:847). A stopped Host takes the decisions as they
/// were shown, all or none, and the start that follows finds them.
#[tokio::test]
async fn the_plugins_of_a_stopped_host_are_as_they_were_decided() {
    use crate::host::{Change, Install, domain};
    use crate::operator::domain::plugins::decide;
    let declaration = |id: &str, grants: &[&str]| json!({"id":id,"namespace":id,"program":std::env::current_exe().unwrap(),"grants":grants});
    let tables = vec![
        declaration("new", &["tool.call"]),
        declaration("old", &[]),
        declaration("unseen", &["tool.call"]),
    ];
    let installs: Vec<Install> = tables
        .iter()
        .map(|table| serde_json::from_value(table.clone()).unwrap())
        .collect();
    let body = |number: u8, plugins: serde_json::Value| json!({"request_id":format!("00000000-0000-4000-8000-0000000000{number:02}"),"plugins":plugins});
    let new = json!({"enabled":true,"permissions":["tool.call"],"declaration":tables[0]});
    let old = json!({"enabled":false,"permissions":[],"declaration":tables[1]});
    let (_temp, mut driver, _readers) = fixture().await;
    let conn = driver.connection();
    domain::apply(conn, &Change::Configure(vec![installs[1].clone()], vec![]))
        .await
        .unwrap();
    async fn state(conn: &mut SqliteConnection) -> Vec<(String, bool, String)> {
        sqlx::query_as("SELECT plugin,enabled,grants FROM host_installations ORDER BY plugin")
            .fetch_all(conn)
            .await
            .unwrap()
    }
    let row = |id: &str, enabled: bool, grants: &str| (id.to_owned(), enabled, grants.to_owned());
    let before = vec![row("old", true, "[]")];
    assert_eq!(state(conn).await, before);

    // Permissions or a declaration that were not shown, and a plugin that is gone, refuse the whole of it.
    let mut wider = new.clone();
    wider["permissions"] = json!([]);
    let mut other = new.clone();
    other["declaration"]["args"] = json!(["later"]);
    for (id, decision, reason) in [
        ("new", wider, "changed"),
        ("new", other, "changed"),
        ("gone", new.clone(), "missing"),
    ] {
        let asked = body(1, json!({"old":old,id:decision}));
        let done = decide(conn, &installs, &tables, &asked).await.unwrap();
        assert_eq!(done["refused"], json!({"plugin":id,"reason":reason}));
        assert_eq!(state(conn).await, before);
    }

    let asked = body(2, json!({"new":new,"old":old}));
    let done = decide(conn, &installs, &tables, &asked).await.unwrap();
    assert_eq!(done["changed"], 2);
    let decided = vec![row("new", true, "[\"tool.call\"]"), row("old", false, "[]")];
    assert_eq!(state(conn).await, decided);
    // The same request answers from its receipt, and another finds nothing to do.
    assert_eq!(
        decide(conn, &installs, &tables, &asked).await.unwrap(),
        done
    );
    let mut again = asked.clone();
    again["request_id"] = body(3, json!({}))["request_id"].clone();
    let nothing = decide(conn, &installs, &tables, &again).await.unwrap();
    assert_eq!(nothing["changed"], 0);
    let mut conflict = asked;
    conflict["plugins"]["old"]["enabled"] = json!(true);
    assert!(decide(conn, &installs, &tables, &conflict).await.is_err());

    // The start: what was decided stays, and the plugin nobody was asked about gets its first approval there.
    domain::apply(conn, &Change::Configure(installs.clone(), vec![]))
        .await
        .unwrap();
    let mut started = decided;
    started.push(row("unseen", true, "[\"tool.call\"]"));
    assert_eq!(state(conn).await, started);
}

/// Two spellings of one QQ number were two accounts. One of them has the number afterwards: a Bot's before a
/// person's, a closed one before an open one of the same person. No two people become one, and a message known
/// under the other spelling is still known.
#[tokio::test]
async fn a_qq_number_has_one_account_and_joins_nobody() {
    use crate::identity::{assignment::Action, person::Change};
    use crate::ingress::admit::{Frame, from_gateway};
    const BEFORE: &str = "00000000-0000-4000-8000-000000000";
    let (_temp, mut driver, _readers) = fixture().await;
    let conn = driver.connection();
    let person = |n: u32| format!("{BEFORE}{n:03}");
    for n in 1..=16 {
        crate::identity::person::apply(conn, &Change::Create(person(n), format!("P{n}")))
            .await
            .unwrap();
    }
    // As an operator could write them before numbers had one spelling. No person: a Bot's own account.
    let mut stages = std::collections::BTreeMap::new();
    for (native, owner) in [
        // Two people with a number each, and one number between them.
        ("0200", Some(1)),
        ("202", Some(1)),
        ("200", Some(2)),
        ("201", Some(2)),
        // One number of one person, whose first spelling an operator closed.
        ("0300", Some(3)),
        ("300", Some(3)),
        // A closed spelling and somebody else's open one.
        ("0310", Some(4)),
        ("310", Some(5)),
        ("0400", Some(6)),
        ("label", Some(7)),
        // The Bot was opened after the person who had its number.
        ("500", Some(8)),
        ("0500", None),
        ("0600", None),
        ("600", None),
        // One person's two spellings, both open.
        ("0700", Some(9)),
        ("700", Some(9)),
    ] {
        let opened = crate::identity::assignment::apply(
            conn,
            &Action::Open {
                platform: "qq".into(),
                namespace: "spelling".into(),
                native: format!("before-{native}"),
                observed: 1,
                person: owner.map(person),
                start: Some(1),
            },
        )
        .await
        .unwrap();
        sqlx::query("UPDATE accounts SET native=? WHERE native=?")
            .bind(native)
            .bind(format!("before-{native}"))
            .execute(&mut *conn)
            .await
            .unwrap();
        stages.insert(
            native,
            (
                opened["account"].as_str().unwrap().to_owned(),
                opened["assignment"].as_str().unwrap().to_owned(),
            ),
        );
    }
    for native in ["0300", "0310"] {
        let close = Action::Enabled {
            stage: stages[native].1.clone(),
            enabled: false,
            at: 2,
        };
        crate::identity::assignment::apply(conn, &close)
            .await
            .unwrap();
    }
    // Merged one after another by a build that left the steps between.
    for n in 11..=16 {
        sqlx::query("UPDATE persons SET current_root=? WHERE id=?")
            .bind(person(n - 1))
            .bind(person(n))
            .execute(&mut *conn)
            .await
            .unwrap();
    }
    let message = |native: &str, source: &str| -> Frame {
        serde_json::from_value(json!({"source":source,"native_id":source,"account":stages[native].0,
            "bot_stage":stages["0600"].1,"space":null,"topic":null,"occurred":10,"observed":20,"kind":"message",
            "segments":[{"type":"text","text":"再说一遍"}]}))
        .unwrap()
    };
    let (first, _) = from_gateway(conn, message("0700", "m1"), true)
        .await
        .unwrap();
    assert_eq!(first["accepted"], true);
    // The plain spelling has messages as well, so it keeps the number.
    for (native, source) in [("700", "m2"), ("0200", "m3")] {
        from_gateway(conn, message(native, source), true)
            .await
            .unwrap();
    }
    sqlx::raw_sql("DROP TABLE qq_account_spellings")
        .execute(&mut *conn)
        .await
        .unwrap();
    sqlx::raw_sql(include_str!("../../migrations/0140_qq_account_numbers.sql"))
        .execute(&mut *conn)
        .await
        .unwrap();

    let current: Vec<(String, Option<String>, String, String)> = sqlx::query_as(
        "SELECT a.native,s.original_person,s.status,a.id FROM accounts a JOIN assignments s ON s.account_id=a.id
         WHERE a.namespace='spelling' ORDER BY a.native",
    )
    .fetch_all(&mut *conn)
    .await
    .unwrap();
    let row = |native: &str, owner: Option<u32>, status: &str, was: &str| {
        (
            native.to_owned(),
            owner.map(person),
            status.to_owned(),
            stages[was].0.clone(),
        )
    };
    assert_eq!(
        current,
        [
            row("0200", Some(1), "disabled", "0200"),
            // The closed account answers for the number of the one person who has both.
            row("0300", Some(3), "disabled", "300"),
            row("0310", Some(4), "disabled", "0310"),
            row("0500", Some(8), "disabled", "500"),
            // Of a Bot's two accounts the one that was in use is the Bot.
            row("0600", None, "disabled", "600"),
            row("0700", Some(9), "active", "0700"),
            row("200", Some(2), "active", "200"),
            row("201", Some(2), "active", "201"),
            row("202", Some(1), "active", "202"),
            row("300", Some(3), "disabled", "0300"),
            row("310", Some(5), "disabled", "310"),
            row("400", Some(6), "active", "0400"),
            row("500", None, "active", "0500"),
            row("600", None, "active", "0600"),
            row("700", Some(9), "active", "700"),
            row("label", Some(7), "active", "label"),
        ]
    );
    let roots: Vec<(String, Option<String>)> =
        sqlx::query_as("SELECT id,current_root FROM persons WHERE id LIKE ?||'%' ORDER BY id")
            .bind(BEFORE)
            .fetch_all(&mut *conn)
            .await
            .unwrap();
    let expected: Vec<_> = (1..=16)
        .map(|n| (person(n), (n > 10).then(|| person(10))))
        .collect();
    assert_eq!(
        roots, expected,
        "a person was joined, or is more than one step from who they are now"
    );

    // A message of the one person is the same message under either spelling, and is not run again. The number
    // two people have shares nothing.
    let (again, created) = from_gateway(conn, message("700", "m1"), true)
        .await
        .unwrap();
    assert_eq!((&again, created), (&first, false));
    let (_, created) = from_gateway(conn, message("200", "m3"), true)
        .await
        .unwrap();
    assert!(created, "one person's message is taken for another's");
}

/// A minute's requests are all counted, however many there are; commands and chat are counted apart,
/// and a refused request takes no place. The minute is the one they were let through in.
#[tokio::test]
async fn a_minute_of_requests_is_counted_whole() {
    use crate::ingress::limits::within;
    let (_temp, mut driver, _readers) = fixture().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    sqlx::raw_sql("INSERT INTO entries(id,scope,space) VALUES('group','group','[\"qq\",\"history\",\"700\"]');
      WITH RECURSIVE n(i) AS(SELECT 2 UNION ALL SELECT i+1 FROM n WHERE i<5006)
      INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
       SELECT i,'scope','m'||i,'group','a','00000000-0000-4000-8000-000000000088','human','self',
        1000,'{\"kind\":\"message\",\"text\":\"hi\"}','[]' FROM n;
      INSERT INTO admitted_requests SELECT id,raw_actor,'[\"qq\",\"history\",\"700\"]','chat',100000
       FROM events WHERE id BETWEEN 2 AND 5000;")
        .execute(&mut *conn)
        .await
        .unwrap();
    // 4999 were let through. Each limit has one place left, and the refused message takes none.
    for limits in [[Some(5000), None], [None, Some(5000)]] {
        assert!(within(conn, 5001, false, 100_000, limits).await.unwrap());
        assert!(!within(conn, 5002, false, 100_000, limits).await.unwrap());
        assert!(within(conn, 5003, true, 100_000, limits).await.unwrap());
        sqlx::query("DELETE FROM admitted_requests WHERE event>5000")
            .execute(&mut *conn)
            .await
            .unwrap();
    }
    let one = [Some(1), Some(1)];
    assert!(within(conn, 5005, false, 160_000, one).await.unwrap());
    let kept: Vec<i64> = sqlx::query_scalar("SELECT event FROM admitted_requests")
        .fetch_all(&mut *conn)
        .await
        .unwrap();
    assert_eq!(kept, [5005], "requests older than the minute are kept");
    // It was seen long before it was let through, and still holds its place for a minute.
    assert!(!within(conn, 5006, false, 161_000, one).await.unwrap());
}

/// A group's switch is counted among its sender's commands and its group's, whether or not the group or the
/// sender is known here. The same switch again keeps its answer and takes no second place.
#[tokio::test]
async fn a_group_switch_is_counted_once_as_a_command() {
    use crate::ingress::{
        group_recovery::Source,
        limits::{Switch, switch_within, within},
    };
    let (_temp, mut driver, _readers) = fixture().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    let asked = |sender: &str, group: &str, occurred: i64, bot: &str| Switch {
        source: Source {
            namespace: "history".into(),
            group: group.into(),
            bot: bot.into(),
            stage: "self".into(),
            sender: sender.into(),
            native: format!("{bot}-{occurred}"),
            occurred,
            session: 1,
        },
        enable: true,
    };
    let limits = [Some(2), Some(3)];
    for (switch, allowed, first) in [
        (asked("1", "700", 1, "2"), true, true),
        (asked("1", "700", 1, "2"), true, false),
        // Another Bot of the group heard the same one.
        (asked("1", "700", 1, "3"), true, false),
        (asked("1", "701", 2, "2"), true, true),
        (asked("1", "702", 3, "2"), false, true),
        (asked("1", "702", 3, "2"), false, false),
        // Nobody this Host knows, in the group's last two places.
        (asked("9", "700", 4, "2"), true, true),
        (asked("8", "700", 5, "2"), true, true),
        (asked("7", "700", 6, "2"), false, true),
    ] {
        assert_eq!(
            switch_within(conn, &switch, 100_000, limits).await.unwrap(),
            json!({"allowed":allowed,"first":first}),
            "{} {}",
            switch.source.sender,
            switch.source.occurred
        );
    }
    // The sender's commands and switches share one minute, and chat has its own.
    assert!(!within(conn, 1, true, 100_000, limits).await.unwrap());
    assert!(within(conn, 1, false, 100_000, limits).await.unwrap());
}

/// What is a command, a confirmation or chat is read once, after the Bot's own mentions in front.
#[tokio::test]
async fn a_message_is_read_the_same_way_for_everyone() {
    use crate::{
        ingress::{
            admit::Frame,
            reading::{Ask, read},
        },
        privacy::confirmation::Request,
    };
    let (_temp, mut driver, _readers) = fixture().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    sqlx::raw_sql("WITH n(i) AS(VALUES(2),(3),(9))
      INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
       SELECT i,'scope','m'||i,'private','a','00000000-0000-4000-8000-000000000088','human','self',1,'{\"kind\":\"message\"}','[]' FROM n;
      INSERT INTO accepted_sources(event_id) VALUES(2);
      INSERT INTO executions(id,source,original_actor,state) VALUES('asked',2,'00000000-0000-4000-8000-000000000088','completed');
      INSERT INTO chat_commands(event,execution,state) VALUES(2,'asked','asked');
      INSERT INTO own_erasure_previews VALUES(3,'00000000-0000-4000-8000-000000000088','[]');")
        .execute(&mut *conn)
        .await
        .unwrap();
    let text = |text: &str| json!([{"type":"text","text":text}]);
    let mention = |account: &str, segment: usize, end: usize| {
        json!({"type":"mention","account":account,"native":"2","label":"Yuki",
            "span":{"segment":segment,"start":0,"end":end}})
    };
    let rendered = |account: &str, said: &str| {
        (
            json!([mention(account, 0, 9), {"type":"text","text":said}]),
            Some(format!("[提及Agent]{said}")),
        )
    };
    let quoted = json!([{"type":"reply","native_id":"1"},{"type":"text","text":"确认 2"}]);
    for ((segments, shown), expected) in [
        (rendered("b", " /ai help"), "command"),
        (rendered("b", " 确认 2"), "confirm"),
        (rendered("b", " 你好"), "chat"),
        (rendered("a", " /ai help"), "chat"),
        ((text("[提及Agent] /ai help"), None), "chat"),
        (
            (
                json!([{"type":"text","text":"@bot /ai help"}, mention("b", 0, 4)]),
                None,
            ),
            "command",
        ),
        ((text("/ai 你好"), None), "chat"),
        ((text("/ai status"), None), "command"),
        ((text("/ai admin session compact"), None), "session"),
        ((text("/ai forgetme"), None), "preview"),
        ((text("/ai forgetme 确认 3"), None), "invalid"),
        ((text("确认 2"), None), "confirm"),
        ((quoted, None), "invalid"),
        ((text("确认 3"), None), "agree"),
        // Nothing waits under this number, whatever else waits.
        ((text("确认 7"), None), "chat"),
        ((text("确认收到"), None), "chat"),
    ] {
        let frame: Frame = serde_json::from_value(json!({"source":"m9","native_id":null,"account":"a",
            "bot_stage":"self","space":null,"topic":null,"occurred":null,"observed":1,"kind":"message",
            "segments":segments,"text":shown}))
        .unwrap();
        let reading = read(conn, 9, &frame).await.unwrap();
        let asked = match reading.ask {
            Ask::Chat => "chat",
            Ask::Session => "session",
            Ask::Command => "command",
            Ask::Plugin(_) => "plugin",
            Ask::Confirm(_) => "confirm",
            Ask::Other(_) => "other",
            Ask::Forget(Request::Preview) => "preview",
            Ask::Forget(Request::Invalid) => "invalid",
            Ask::Forget(Request::Agree(_)) => "agree",
        };
        assert_eq!(asked, expected, "{}", reading.text);
    }
}

/// What a limit refused stays a message of its conversation, and memory takes nothing from it.
#[tokio::test]
async fn a_refused_message_stays_in_the_history() {
    let (_temp, mut driver, _readers) = fixture().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    sqlx::query("INSERT INTO accepted_sources(event_id) VALUES(1)")
        .execute(&mut *conn)
        .await
        .unwrap();
    let person = "00000000-0000-4000-8000-000000000088";
    sqlx::query(
        "INSERT INTO executions(id,source,original_actor,state) VALUES('refused',1,?,'pending')",
    )
    .bind(person)
    .execute(&mut *conn)
    .await
    .unwrap();
    sqlx::query("INSERT INTO limited_inputs(event,execution,notice) VALUES(1,'refused','late')")
        .execute(&mut *conn)
        .await
        .unwrap();
    let shown: (bool, bool) = sqlx::query_as(&format!(
        "SELECT (SELECT visible FROM history_items WHERE source_event=1),NOT {}",
        crate::context::event::command("1")
    ))
    .fetch_one(conn)
    .await
    .unwrap();
    assert_eq!(shown, (true, false));
}

async fn close_group(conn: &mut SqliteConnection, group: &str) {
    sqlx::query("INSERT INTO recovered_groups(namespace,native_group,stage,enabled,revision) VALUES('history',?,NULL,0,1)
        ON CONFLICT(namespace,native_group) DO UPDATE SET enabled=0,revision=revision+1")
        .bind(group)
        .execute(conn)
        .await
        .unwrap();
}

/// r2 B1: a command already queued for the plugin when its group closes is checked again where it
/// is dispatched. It never reaches the plugin, settles as refused, and stays refused when the group
/// opens again at once.
#[tokio::test]
async fn a_command_queued_before_its_group_closed_is_refused_at_dispatch() {
    use crate::host::calls;
    let (_temp, mut driver, _readers) = fixture().await;
    let conn = driver.connection();
    let (request, generation) = queued_command(conn, r#"["qq","history","700"]"#).await;
    let opened = calls::apply(conn, &calls::Change::Open(request.clone()))
        .await
        .unwrap();
    close_group(conn, "700").await;
    let dispatched = calls::apply(
        conn,
        &calls::Change::Dispatch {
            handle: opened["handle"].as_str().unwrap().to_owned(),
            plugin: "game".into(),
            generation,
        },
    )
    .await;
    let states: (String, String, String) = sqlx::query_as(
        "SELECT c.state,o.state,e.state FROM host_calls c JOIN operations o ON o.namespace=c.execution
         AND o.operation_id=c.operation JOIN host_command_events e ON e.event=2 WHERE c.operation='command:2'",
    )
    .fetch_one(&mut *conn)
    .await
    .unwrap();
    assert_eq!(
        (states.0.as_str(), states.1.as_str(), states.2.as_str()),
        ("not_dispatched", "intent", "refused"),
        "a command dispatched after its group closed reached the plugin ({dispatched:?})"
    );
    sqlx::query(
        "UPDATE recovered_groups SET enabled=1,revision=revision+1 WHERE native_group='700'",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    assert!(
        calls::apply(conn, &calls::Change::Open(request))
            .await
            .is_err(),
        "a command refused while its group was closed ran once the group opened again"
    );
    let state: String = sqlx::query_scalar("SELECT state FROM host_command_events WHERE event=2")
        .fetch_one(&mut *conn)
        .await
        .unwrap();
    assert_eq!(state, "refused");
}

/// r2 B2: the group named by its bare OneBot value is the receiving Bot's group of that number, and
/// its switch holds for the command as for the namespaced address.
#[tokio::test]
async fn a_command_from_a_bare_group_value_is_refused_while_the_group_is_closed() {
    use crate::host::calls;
    let (_temp, mut driver, _readers) = fixture().await;
    let conn = driver.connection();
    let (request, _) = queued_command(conn, "701").await;
    close_group(conn, "701").await;
    let opened = calls::apply(conn, &calls::Change::Open(request)).await;
    assert!(
        opened
            .as_ref()
            .is_err_and(|e| e.is::<crate::ingress::group_recovery::Closed>()),
        "a command from the closed group's bare value was queued for the plugin"
    );
}

/// r3 B1: a command already open for the plugin when a superuser closes its group, then opens it again
/// at once, is still refused where it would leave: the disable settled it.
#[tokio::test]
async fn a_command_open_before_a_disable_stays_refused_after_a_quick_enable() {
    use crate::{
        host::calls,
        ingress::group_recovery::{self, Disable, Source},
    };
    let (_temp, mut driver, _readers) = fixture().await;
    let conn = driver.connection();
    let (request, generation) = queued_command(conn, r#"["qq","history","700"]"#).await;
    let opened = calls::apply(conn, &calls::Change::Open(request))
        .await
        .unwrap();
    // The human 1 is a superuser; Bot 2 receives the group.
    sqlx::raw_sql(
        "UPDATE persons SET admin=1;
         INSERT INTO assignment_states(stage,at,status) VALUES('human',1,'active'),('self',1,'active');",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    let source = Source {
        namespace: "history".into(),
        group: "700".into(),
        bot: "2".into(),
        stage: "self".into(),
        sender: "1".into(),
        native: "off".into(),
        occurred: 5,
        session: 1,
    };
    let disabled = group_recovery::disable(
        conn,
        &Disable {
            source,
            before: None,
        },
    )
    .await
    .unwrap();
    assert_eq!(disabled, json!("disabled"));
    sqlx::query("UPDATE recovered_groups SET enabled=1,revision=revision+1")
        .execute(&mut *conn)
        .await
        .unwrap();
    let dispatched = calls::apply(
        conn,
        &calls::Change::Dispatch {
            handle: opened["handle"].as_str().unwrap().to_owned(),
            plugin: "game".into(),
            generation,
        },
    )
    .await;
    let states: (String, String, String) = sqlx::query_as(
        "SELECT c.state,o.state,e.state FROM host_calls c JOIN operations o ON o.namespace=c.execution
         AND o.operation_id=c.operation JOIN host_command_events e ON e.event=2 WHERE c.operation='command:2'",
    )
    .fetch_one(&mut *conn)
    .await
    .unwrap();
    assert_eq!(
        (states.0.as_str(), states.1.as_str(), states.2.as_str()),
        ("not_dispatched", "intent", "refused"),
        "a command queued before a disable reached the plugin after a quick enable ({dispatched:?})"
    );
}

const HERE: crate::memory::upkeep::Place<'static> = crate::memory::upkeep::Place {
    name: "Yuki",
    zone: "Asia/Shanghai",
    vectors: None,
};

/// What an import brought is neither reflected on nor organised again, and what was said here before it still is.
#[tokio::test]
async fn an_import_is_taken_over_without_touching_what_was_here() {
    use crate::memory::upkeep::{self, Claim};
    let (_temp, mut driver, readers) = fixture().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    sqlx::raw_sql(
        "UPDATE events SET envelope='{\"source\":\"new\",\"account\":\"a\",\"bot_stage\":\"self\",\"observed\":1,\"kind\":\"message\",\"segments\":[{\"type\":\"text\",\"text\":\"canary\"}]}';
         INSERT INTO events(id,source_scope,source_key,entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,envelope,mentions)
          SELECT 2,source_scope,'old',entry_id,account_id,raw_actor,actor_stage,bot_stage,observed_at,replace(envelope,'canary','brought'),mentions FROM events WHERE id=1;
         INSERT INTO accepted_sources VALUES(2);
         INSERT INTO executions(id,source,original_actor,state) VALUES('run',2,'00000000-0000-4000-8000-000000000088','running');
         INSERT INTO memory_facts(id,kind,person,visibility,fact_key,created_execution,status) VALUES
          ('one','person','00000000-0000-4000-8000-000000000088','subject','drink','run','active'),
          ('two','person','00000000-0000-4000-8000-000000000088','subject','drink','run','active');
         INSERT INTO memory_versions(fact,revision,body,confidence,execution) SELECT id,1,'likes green tea',0.9,'run' FROM memory_facts;
         INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,event,quote)
          SELECT id,'event','2','v'||id,'private','00000000-0000-4000-8000-000000000088','run',2,'brought' FROM memory_facts;
         INSERT INTO upgrade_vector_holds SELECT id,revision FROM memory_facts;",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    let slots = ["2026-01-01:04".to_owned()];
    // At six in the morning of that day, so that the nights and hours since are still to come.
    let now = 1_767_218_400_000;
    upkeep::taken_over(conn, 1, &slots, &slots, now)
        .await
        .unwrap();
    let used: Vec<(String, String)> = sqlx::query_as(
        "SELECT kind,state FROM memory_upkeep_runs WHERE slot='2026-01-01:04' ORDER BY kind",
    )
    .fetch_all(&mut *conn)
    .await
    .unwrap();
    let ended = |kind: &str| (kind.to_owned(), "completed".to_owned());
    assert_eq!(used, [ended("dream"), ended("reflection")]);
    let open = async |conn: &mut sqlx::SqliteConnection, kind: &str| {
        let opened = upkeep::open(conn, "memory", kind, HERE.zone, true)
            .await
            .unwrap();
        opened["run"].as_str().unwrap().to_owned()
    };
    let run = open(&mut *conn, "reflection").await;
    let claim = upkeep::claim(conn, "memory", &run, &HERE).await.unwrap();
    let Claim::New(_, prepared) = claim else {
        panic!("the message from before the import is still due")
    };
    let read = prepared.input.to_string();
    assert!(read.contains("canary") && !read.contains("brought"));
    let run = open(&mut *conn, "dream").await;
    upkeep::claim(conn, "memory", &run, &HERE).await.unwrap();
    let due = upkeep::partitions(conn, "memory", &run, "", None)
        .await
        .unwrap();
    assert!(due.is_empty());
    // The profile somebody else keeps of them counts as made from what came along.
    let made: Vec<(String, bool)> =
        sqlx::query_as("SELECT audience,signature IS NOT NULL FROM memory_profiles")
            .fetch_all(&mut *conn)
            .await
            .unwrap();
    assert_eq!(made, [("private".to_owned(), true)]);
    readers.close().await;
}

/// Two memories of one person that say the same, and what the group heard of it.
async fn seed_tea(conn: &mut sqlx::SqliteConnection) {
    sqlx::raw_sql(
        "INSERT INTO accepted_sources VALUES(1);
         INSERT INTO executions(id,source,original_actor,state) VALUES('run',1,'00000000-0000-4000-8000-000000000088','running');
         INSERT INTO memory_facts(id,kind,person,space,visibility,fact_key,created_execution,status) VALUES
          ('one','person','00000000-0000-4000-8000-000000000088',NULL,'subject','drink','run','active'),
          ('two','person','00000000-0000-4000-8000-000000000088',NULL,'subject','drink','run','active'),
          ('here','person_group','00000000-0000-4000-8000-000000000088','room','subject','drink','run','active');
         INSERT INTO memory_versions(fact,revision,body,confidence,execution) SELECT id,1,'likes green tea with honey',0.9,'run' FROM memory_facts;
         INSERT INTO extract_fact_details(fact,category,kind,importance,temporal_mode) SELECT id,'preference','preference',3,'persistent' FROM memory_facts;
         INSERT INTO memory_evidence(fact,kind,source_key,source_version,entry,author,origin_execution,event,quote)
          SELECT id,'event','1','v'||id,'private','00000000-0000-4000-8000-000000000088','run',1,'canary' FROM memory_facts;",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
}

/// A night's consolidation on the real schema: planned inside one partition, applied once, and taken back.
#[tokio::test]
async fn upkeep_merges_inside_one_partition_once_and_can_take_it_back() {
    use crate::memory::upkeep::{self, Claim, Reply};
    let (_temp, mut driver, readers) = fixture().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    seed_tea(conn).await;
    let opened = upkeep::open(conn, "memory", "dream", HERE.zone, true)
        .await
        .unwrap();
    let run = opened["run"].as_str().unwrap().to_owned();
    let claim = upkeep::claim(conn, "memory", &run, &HERE).await.unwrap();
    assert!(matches!(claim, Claim::Idle(phase) if phase == "organize"));
    let numbers: Vec<i64> = sqlx::query_scalar("SELECT number FROM memory_facts ORDER BY number")
        .fetch_all(&mut *conn)
        .await
        .unwrap();
    let partitions = upkeep::partitions(conn, "memory", &run, "", None)
        .await
        .unwrap();
    let page = upkeep::page(&partitions);
    assert_eq!(page["partitions"].as_array().unwrap().len(), 2);
    // The group's fact is never offered with the person's own, and naming them together is refused.
    let mixed = [vec![numbers[0], numbers[2]]];
    assert!(
        upkeep::queue(conn, "memory", &run, &mixed, &[])
            .await
            .is_err()
    );
    let pair = [vec![numbers[0], numbers[1]]];
    upkeep::queue(conn, "memory", &run, &pair, &[numbers[2]])
        .await
        .unwrap();
    let claim = upkeep::claim(conn, "memory", &run, &HERE).await.unwrap();
    let Claim::New(id, prepared) = claim else {
        panic!("a cluster is due")
    };
    sqlx::raw_sql(
        "INSERT INTO main_origins(ref,kind,conversation) VALUES('upkeep','plugin','private');
        INSERT INTO executions(id,origin,state) VALUES('call','upkeep','running')",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    upkeep::bind(conn, "call", &prepared).await.unwrap();
    upkeep::opened(conn, "memory", &id, "call", &prepared)
        .await
        .unwrap();
    upkeep::current(conn, "call").await.unwrap();
    // The Host names the one request an item may make, and counts it when it leaves.
    let call = format!("{id}:1");
    let admits = async |conn: &mut sqlx::SqliteConnection, call: &str, purpose: &str| {
        upkeep::admits(conn, "call", call, purpose).await.unwrap()
    };
    assert!(admits(&mut *conn, &call, "dream").await);
    assert!(!admits(&mut *conn, "another", "dream").await);
    assert!(!admits(&mut *conn, &call, "select").await);
    upkeep::leaving(conn, "call").await.unwrap();
    let sent: (i64, i64) = sqlx::query_as(
        "SELECT r.calls,i.sent FROM memory_upkeep_runs r JOIN memory_upkeep_items i ON i.run=r.id WHERE i.execution='call'",
    )
    .fetch_one(&mut *conn)
    .await
    .unwrap();
    assert_eq!(sent, (1, 1));
    // An unusable reply gets one repair and changes nothing.
    let (item, repair) = upkeep::settle(conn, "memory", &id, Reply::Value(json!([])))
        .await
        .unwrap();
    assert!(repair && item.attempt == 2);
    let merge = json!({"actions":[{"operation":"merge","source_refs":["memory_1","memory_2"],"anchor_ref":"memory_2"}]});
    for _ in 0..2 {
        let (item, repair) = upkeep::settle(conn, "memory", &id, Reply::Value(merge.clone()))
            .await
            .unwrap();
        assert_eq!(
            (item.state.as_str(), item.reason, repair),
            ("applied", None, false)
        );
    }
    let states = "SELECT id,revision,status FROM memory_facts ORDER BY number";
    let facts: Vec<(String, i64, String)> =
        sqlx::query_as(states).fetch_all(&mut *conn).await.unwrap();
    assert_eq!(facts[0], ("one".into(), 2, "retracted".into()));
    assert_eq!(facts[1], ("two".into(), 1, "active".into()));
    let proofs = "SELECT count(*) FROM memory_evidence WHERE fact='two'";
    let count: i64 = sqlx::query_scalar(proofs)
        .fetch_one(&mut *conn)
        .await
        .unwrap();
    assert_eq!(count, 2);
    assert!(upkeep::current(conn, "call").await.is_err());
    // Nothing is taken back while the run is still at work.
    assert!(
        upkeep::rollback(conn, Some("memory"), Some(&run), None)
            .await
            .is_err()
    );
    sqlx::query("UPDATE memory_upkeep_runs SET state='completed',completed_at='now' WHERE id=?")
        .bind(&run)
        .execute(&mut *conn)
        .await
        .unwrap();
    let undone = upkeep::rollback(conn, Some("memory"), Some(&run), None)
        .await
        .unwrap();
    assert_eq!(undone["operations"][0]["rolled_back"], true);
    let bases: i64 = sqlx::query_scalar(
        "SELECT count(DISTINCT execution) FROM memory_versions WHERE fact='one' AND revision>1",
    )
    .fetch_one(&mut *conn)
    .await
    .unwrap();
    assert_eq!(bases, 1, "what was taken back rests on the undo alone");
    let facts: Vec<(String, i64, String)> =
        sqlx::query_as(states).fetch_all(&mut *conn).await.unwrap();
    assert_eq!(facts[0], ("one".into(), 3, "active".into()));
    let body: String =
        sqlx::query_scalar("SELECT body FROM memory_versions WHERE fact='one' AND revision=3")
            .fetch_one(&mut *conn)
            .await
            .unwrap();
    assert_eq!(body, "likes green tea with honey");
    let count: i64 = sqlx::query_scalar(proofs)
        .fetch_one(&mut *conn)
        .await
        .unwrap();
    assert_eq!(count, 1);
    readers.close().await;
}

/// A plan waits for the person who asked for it: one group's answer is bought to be looked at and nothing changes; the
/// started run uses that same answer; a cancelled one asks nothing more; and a rollback stops at a later change.
#[tokio::test]
async fn a_plan_asks_nothing_until_somebody_does_and_applies_what_it_showed() {
    use crate::memory::upkeep::{self, Claim, Reply, manual};
    let (_temp, mut driver, readers) = fixture().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    seed_tea(conn).await;
    let refused = manual::plan(conn, 1).await.err().unwrap();
    assert!(crate::said(&*refused).contains("没有运行"));
    sqlx::query("INSERT INTO host_installations(plugin,namespace,revision,grants,tools,enabled,online) VALUES('memory','memory','1','[\"maintenance.upkeep.next\"]','[]',1,1)")
        .execute(&mut *conn)
        .await
        .unwrap();
    assert!(manual::plan(conn, 1).await.unwrap().changed);
    assert!(!manual::plan(conn, 1).await.unwrap().changed);
    assert!(manual::waits(conn, 1, "dream plan", "").await.unwrap());
    let (run, state): (String, String) = sqlx::query_as("SELECT id,state FROM memory_upkeep_runs")
        .fetch_one(&mut *conn)
        .await
        .unwrap();
    assert_eq!(state, "planned");
    assert_eq!(
        upkeep::asked(conn, "memory", "dream", false).await.unwrap()["run"],
        json!(run)
    );
    let numbers: Vec<i64> = sqlx::query_scalar("SELECT number FROM memory_facts ORDER BY number")
        .fetch_all(&mut *conn)
        .await
        .unwrap();
    upkeep::queue(conn, "memory", &run, &[vec![numbers[0], numbers[1]]], &[])
        .await
        .unwrap();
    assert!(!manual::waits(conn, 1, "dream plan", "").await.unwrap());
    // What starting it may cost is counted on the models of the route it would be asked on.
    let route = json!({"profile":{"endpoint":"http://127.0.0.1:9/v1/chat/completions","model":"fixture","name":"Yuki","merge_ms":0,
        "root_slots":4,"max_input_units":100000,"max_output":128},"purposes":["dream"],"origins":["maintenance"],"entries":["private"]});
    sqlx::query("INSERT INTO host_aux_routes VALUES('memory','1','dream',?)")
        .bind(route.to_string())
        .execute(&mut *conn)
        .await
        .unwrap();
    let text = manual::plan(conn, 1).await.unwrap().text;
    assert!(text.contains("候选簇 1，预计最多调用 2 次"), "{text}");
    sqlx::query("DELETE FROM host_aux_routes")
        .execute(&mut *conn)
        .await
        .unwrap();
    let claim = upkeep::claim(conn, "memory", &run, &HERE).await.unwrap();
    assert!(matches!(claim, Claim::Idle(phase) if phase == "planned"));
    assert!(manual::back(conn, "run", &run).await.is_err());

    sqlx::raw_sql(
        "UPDATE memory_upkeep_items SET preview='asked',asked_at=unixepoch('now');
         INSERT INTO main_origins(ref,kind,conversation) VALUES('upkeep','plugin','private');
         INSERT INTO executions(id,origin,state) VALUES('call','upkeep','running')",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    let group: i64 = sqlx::query_scalar("SELECT number FROM memory_upkeep_items")
        .fetch_one(&mut *conn)
        .await
        .unwrap();
    let asked = format!("{run} {group}");
    assert!(
        manual::waits(conn, 1, "dream preview", &asked)
            .await
            .unwrap()
    );
    let claim = upkeep::claim(conn, "memory", &run, &HERE).await.unwrap();
    let Claim::New(id, prepared) = claim else {
        panic!("the group somebody wants to see is due")
    };
    upkeep::bind(conn, "call", &prepared).await.unwrap();
    upkeep::opened(conn, "memory", &id, "call", &prepared)
        .await
        .unwrap();
    upkeep::current(conn, "call").await.unwrap();
    upkeep::leaving(conn, "call").await.unwrap();
    let merge = json!({"actions":[{"operation":"merge","source_refs":["memory_1","memory_2"],"anchor_ref":"memory_2"}]});
    let (item, repair) = upkeep::settle(conn, "memory", &id, Reply::Value(merge.clone()))
        .await
        .unwrap();
    assert_eq!((item.state.as_str(), repair), ("open", false));
    let states = "SELECT status FROM memory_facts ORDER BY number";
    let facts: Vec<String> = sqlx::query_scalar(states)
        .fetch_all(&mut *conn)
        .await
        .unwrap();
    assert_eq!(facts, ["active", "active", "active"]);
    let shown = manual::preview(conn, "run", &run, group).await.unwrap();
    assert!(shown.text.contains("merge") && shown.text.contains("尚未写入"));
    let claim = upkeep::claim(conn, "memory", &run, &HERE).await.unwrap();
    assert!(matches!(claim, Claim::Idle(phase) if phase == "planned"));

    // Cancelled: the request is refused where it would leave, and the run is not offered again.
    manual::cancel(conn, &run).await.unwrap();
    assert!(manual::cancel(conn, &run).await.is_err());
    assert!(upkeep::current(conn, "call").await.is_err());
    assert!(upkeep::asked(conn, "memory", "dream", true).await.unwrap()["run"].is_null());
    // Going on needs a model, which this deployment does not have.
    let refused = manual::start(conn, &run, manual::RESUME)
        .await
        .err()
        .unwrap();
    assert!(crate::said(&*refused).contains("没有配置可用的模型"));
    sqlx::query("UPDATE memory_upkeep_runs SET state='running',completed_at=NULL")
        .execute(&mut *conn)
        .await
        .unwrap();
    let Claim::Open(again) = upkeep::claim(conn, "memory", &run, &HERE).await.unwrap() else {
        panic!("the answer that was shown is used")
    };
    assert_eq!(
        (again.call(), again.execution),
        (item.call(), item.execution)
    );
    let (item, _) = upkeep::settle(conn, "memory", &id, Reply::Value(merge))
        .await
        .unwrap();
    assert_eq!(item.state, "applied");
    sqlx::raw_sql(
        "UPDATE memory_upkeep_runs SET state='completed',completed_at='now';
         INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES('two',2,'likes black tea',0.9,'run');
         UPDATE memory_facts SET revision=2 WHERE id='two'",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    let stopped = manual::back(conn, "run", &run).await.unwrap();
    assert!(!stopped.changed && stopped.text.contains("后来又变了"));
    let facts: Vec<String> = sqlx::query_scalar(states)
        .fetch_all(&mut *conn)
        .await
        .unwrap();
    assert_eq!(facts, ["retracted", "active", "active"]);
    readers.close().await;
}

/// Joining and settling keep to one person and one place, and lose neither evidence nor history.
#[tokio::test]
async fn memories_are_joined_and_settled_inside_one_audience() {
    use crate::memory::upkeep::join;
    let (_temp, mut driver, readers) = fixture().await;
    let conn = driver.connection();
    seed_history_event(conn).await;
    seed_tea(conn).await;
    let numbers: Vec<i64> = sqlx::query_scalar("SELECT number FROM memory_facts ORDER BY number")
        .fetch_all(&mut *conn)
        .await
        .unwrap();
    let (one, two, here) = (numbers[0], numbers[1], numbers[2]);
    for (source, target) in [(one, one), (one, here), (one, here + 1)] {
        assert!(join::merge(conn, "run", source, target).await.is_err());
    }
    assert!(
        join::resolve(conn, "run", "/ai ", one, &[two, here])
            .await
            .is_err()
    );
    let states = "SELECT s.status,s.conflict_state FROM memory_fact_states s JOIN memory_facts f ON f.id=s.id ORDER BY f.number";
    let clear = |status: &str| (status.to_owned(), "clear".to_owned());
    let found: Vec<(String, String)> = sqlx::query_as(states).fetch_all(&mut *conn).await.unwrap();
    assert_eq!(found, [clear("active"), clear("active"), clear("active")]);
    // A disputed alternative is chosen: its own words come back, and the other one goes.
    sqlx::raw_sql(
        "UPDATE memory_facts SET status='retracted',revision=2 WHERE id='two';
         INSERT INTO memory_versions(fact,revision,body,confidence,execution) VALUES('two',2,NULL,0.9,'run');
         INSERT INTO memory_conflict_flags(fact,role) VALUES('one','original'),('two','alternative')",
    )
    .execute(&mut *conn)
    .await
    .unwrap();
    let text = join::resolve(conn, "run", "/ai ", two, &[one, one, two])
        .await
        .unwrap();
    assert!(text.contains("失效 1 条") && text.contains("/ai memory restore"));
    let body: String = sqlx::query_scalar("SELECT v.body FROM memory_versions v JOIN memory_facts f ON f.id=v.fact AND f.revision=v.revision WHERE f.id='two'")
        .fetch_one(&mut *conn)
        .await
        .unwrap();
    assert_eq!(body, "likes green tea with honey");
    let found: Vec<(String, String)> = sqlx::query_as(states).fetch_all(&mut *conn).await.unwrap();
    assert_eq!(
        found,
        [clear("retracted"), clear("active"), clear("active")]
    );
    assert!(join::merge(conn, "run", one, two).await.is_err());
    // Past its end, a memory goes out of use once.
    sqlx::query("UPDATE extract_fact_details SET temporal_mode='temporary',valid_until='2020-01-01T00:00:00Z' WHERE fact='two'")
        .execute(&mut *conn)
        .await
        .unwrap();
    assert!(
        join::expire(conn, "run")
            .await
            .unwrap()
            .contains("更新 1 条")
    );
    assert!(
        join::expire(conn, "run")
            .await
            .unwrap()
            .contains("更新 0 条")
    );
    sqlx::query("DELETE FROM memory_retrieval_fts")
        .execute(&mut *conn)
        .await
        .unwrap();
    let text = join::reindex(conn).await.unwrap();
    assert_eq!(text, "记忆索引已重建：事实 1，索引 1，缺失 0，孤儿 0。");
    readers.close().await;
}
