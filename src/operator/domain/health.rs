use super::*;
use std::{collections::BTreeMap, sync::Mutex};
use tokio::task::{AbortHandle, JoinHandle};

#[derive(Default)]
pub(super) struct Workers(Mutex<BTreeMap<&'static str, (bool, Option<AbortHandle>)>>);
impl Service {
    pub(crate) fn worker_state(&self, name: &str) -> (bool, bool) {
        self.workers
            .0
            .lock()
            .expect("worker registry")
            .get(name)
            .map_or((false, false), |(enabled, handle)| {
                (*enabled, handle.as_ref().is_some_and(|h| !h.is_finished()))
            })
    }

    pub(crate) fn worker(&self, name: &'static str, enabled: bool, task: Option<&JoinHandle<()>>) {
        self.workers
            .0
            .lock()
            .expect("worker registry")
            .insert(name, (enabled, task.map(JoinHandle::abort_handle)));
    }
}
pub(super) async fn read(store: &Store, service: &Service) -> Result<Value> {
    let now =
        crate::host::personal::credentials::stamp(crate::host::personal::credentials::now()?)?;
    let mut rows:Vec<Value>=service.workers.0.lock().expect("worker registry").iter().map(|(name,(enabled,handle))|json!({
        "name":name,"enabled":enabled,"running":handle.as_ref().is_some_and(|h|!h.is_finished()),"healthy":null,"checked_at":now
    })).collect();
    let h = store.health().await;
    rows.push(json!({"name":"database","enabled":true,"running":null,"healthy":h.reader_ok&&h.writer_accepting,
        "read_available":h.reader_ok,"writer_accepting":h.writer_accepting,"checked_at":now}));
    if let Some(host) = &store.host {
        for mut row in host.runtime_health(store).await? {
            row["checked_at"] = json!(now);
            rows.push(row);
        }
    }
    for (name, platform) in crate::gateway::health::platforms(store).await? {
        let mut row = platform.summary();
        row["name"] = json!(name);
        row["last_error_category"] = json!(platform.error());
        row["checked_at"] = json!(now);
        rows.push(row);
    }
    let mut state = crate::host::maintenance_state(store).await?;
    let mut reflection = state["reflection"].take();
    reflection["name"] = json!("memory_self_reflection");
    reflection["checked_at"] = json!(now);
    reflection["healthy"] = Value::Null;
    let budget = store.reflection_budget.clone().unwrap_or_default();
    let mut db = store.readers().begin().await?;
    budget.health(&mut db, &mut reflection).await?;
    let work = work_summary(&mut db).await?;
    let active = active_schedules(&mut db).await?;
    for row in &mut rows {
        match row["name"].as_str() {
            Some("work") => {
                let enabled = row["enabled"] == true;
                let running = row["running"] == true;
                let runtime = store.active_turns.runtime_status(enabled, running);
                let target = row.as_object_mut().ok_or("invalid worker row")?;
                target.extend(runtime.as_object().ok_or("missing runtime fields")?.clone());
                target.extend(work.as_object().ok_or("missing Work history")?.clone());
            }
            Some("watchdog") => {
                let state = crate::runtime::main::watchdog::health(store, &mut db).await?;
                let target = row.as_object_mut().ok_or("invalid worker row")?;
                target.extend(state.as_object().ok_or("missing watchdog state")?.clone());
            }
            Some("automation") => row["active_count"] = json!(active),
            Some("memory_maintenance") => {
                row["last_success_at"] = state["last_success_at"].take();
            }
            _ => {}
        }
    }
    let mut audit = consistency(&mut db).await?;
    audit["checked_at"] = json!(now);
    rows.push(audit);
    let mut dream = state["dream"].take();
    dream["checked_at"] = json!(now);
    dream_history(&mut db, &mut dream).await?;
    rows.push(dream);
    db.commit().await?;
    rows.push(reflection);
    // Core has no evidence of a remote execd completion receiver's process health.
    rows.push(json!({"name":"persistent_environment","enabled":null,"running":null,"healthy":null,
        "completion_receiver_running":null,"error_category":"external_health_not_reported","checked_at":now}));
    Ok(json!(rows))
}

// Run all protected history reads in one snapshot. The management domain
// checks control.health.read again after the snapshot and before publication.
async fn work_summary(db: &mut SqliteConnection) -> Result<Value> {
    let (pending, active, waits, oldest): (i64, i64, i64, i64) = sqlx::query_as(
        "WITH pending(created) AS (
            SELECT e.observed_at FROM main_inputs i JOIN events e ON e.id=i.event
            JOIN executions x ON x.id=i.execution
            WHERE NOT i.consumed AND NOT x.cancelled AND x.state IN ('pending','running')
            UNION ALL SELECT updated FROM work_nodes WHERE status='queued'
         ), waiting AS (SELECT created FROM work_waits WHERE state='armed')
         SELECT coalesce(max(0,unixepoch()-(SELECT min(created) FROM pending)/1000),0),
                (SELECT count(*) FROM work_nodes WHERE status NOT IN ('completed','failed','cancelled')),
                (SELECT count(*) FROM waiting),
                coalesce(max(0,unixepoch()-(SELECT min(created) FROM waiting)/1000),0)",
    )
    .fetch_one(db)
    .await?;
    Ok(json!({
        "pending_oldest_seconds":pending,"active_work_count":active,
        "active_wait_count":waits,"active_wait_oldest_seconds":oldest
    }))
}

async fn active_schedules(db: &mut SqliteConnection) -> Result<i64> {
    Ok(
        sqlx::query_scalar("SELECT count(*) FROM schedules WHERE status='active'")
            .fetch_one(db)
            .await?,
    )
}

async fn consistency(db: &mut SqliteConnection) -> Result<Value> {
    // Rust stores the successor in either an equivalence or an attribution.
    // Check that the edge still points to a real target, even on damaged data.
    let (contested, missing): (i64, i64) = sqlx::query_as(
        "SELECT count(*) FILTER(WHERE status='active' AND conflict_state='contested'),
                count(*) FILTER(WHERE status='superseded'
                    AND NOT EXISTS(SELECT 1 FROM memory_equivalences e
                        JOIN memory_facts t ON t.id=e.target WHERE e.source=s.id)
                    AND NOT EXISTS(SELECT 1 FROM memory_attributions a
                        JOIN memory_facts t ON t.id=a.fact WHERE a.supersedes=s.id))
         FROM memory_fact_states s",
    )
    .fetch_one(db)
    .await?;
    Ok(
        json!({"name":"memory_consistency","active_contested_count":contested,
              "superseded_without_chain_count":missing,"healthy":missing==0}),
    )
}

/// Every Dream, Yuki's own and the plugins', with when it ended: a failed one was never published.
pub(crate) const DREAM_RUNS: &str = "SELECT id,status,'resident' AS source,0 AS rolled_back,
   coalesce(completed_at,started_at) AS stamp,rowid AS ordinal FROM memory_dream_runs
  UNION ALL SELECT run,status,'plugin',rolled_back,finished_at,rowid FROM maintenance_dream_runs";
async fn dream_history(db: &mut SqliteConnection, result: &mut Value) -> Result<()> {
    let count: i64 = sqlx::query_scalar(
        "SELECT (SELECT count(*) FROM memory_dream_runs) +
                (SELECT count(*) FROM maintenance_dream_runs)",
    )
    .fetch_one(&mut *db)
    .await?;
    let runs = sqlx::query_as::<_, (String, String, String, bool)>(&format!(
        "SELECT id,status,source,rolled_back FROM({DREAM_RUNS})
          ORDER BY (status='running') DESC,julianday(stamp) DESC,ordinal DESC,source LIMIT 20"
    ))
    .fetch_all(db)
    .await?;
    result["name"] = json!("memory_dream_worker");
    result["healthy"] = Value::Null;
    result["run_count"] = json!(count);
    result["last_run_status"] = json!(runs.first().map(|row| &row.1));
    result["recent_runs"] = Value::Array(
        runs.into_iter()
            .map(|(id, status, source, rolled_back)| {
                json!({"id":id,"status":status,"source":source,"rolled_back":rolled_back})
            })
            .collect(),
    );
    Ok(())
}

#[cfg(test)]
pub(crate) async fn assert_history_isolation(store: &Store) {
    use axum::extract::State;
    use std::time::Duration;
    use tokio::time::timeout;

    let _other = store.readers().acquire().await.unwrap();
    for phase in ["work", "automation", "dream", "audit", "reflection"] {
        let mut db = store.readers().acquire().await.unwrap();
        let (reached, gate) = tokio::sync::oneshot::channel();
        let (resume, release) = std::sync::mpsc::channel();
        // Stop the actual SQLite VM in the protected query, after its first
        // instruction. Do not block a Tokio worker or rely on artificial delay.
        let mut signal = Some(reached);
        db.lock_handle()
            .await
            .unwrap()
            .set_progress_handler(1, move || {
                if let Some(sender) = signal.take() {
                    let _ = sender.send(());
                    return release.recv_timeout(Duration::from_secs(10)).is_ok();
                }
                true
            });
        let detail = async {
            match phase {
                "work" => {
                    let summary = work_summary(&mut db).await.unwrap();
                    assert_eq!(summary["active_work_count"], 2);
                    assert_eq!(summary["active_wait_count"], 1);
                    assert!(summary["pending_oldest_seconds"].as_i64().unwrap() > 0);
                    assert!(summary["active_wait_oldest_seconds"].as_i64().unwrap() > 0);
                }
                "automation" => assert_eq!(active_schedules(&mut db).await.unwrap(), 1),
                "dream" => {
                    let mut history = json!({});
                    dream_history(&mut db, &mut history).await.unwrap();
                    assert_eq!(history["run_count"], 1);
                    assert_eq!(history["recent_runs"][0]["id"], "private-dream");
                    assert_eq!(history["last_run_status"], "completed");
                }
                "audit" => {
                    let report = consistency(&mut db).await.unwrap();
                    assert_eq!(report["active_contested_count"], 1);
                    assert_eq!(report["superseded_without_chain_count"], 0);
                }
                _ => {
                    let mut report = json!({});
                    crate::host::maintenance::ReflectionBudget::default()
                        .health(&mut db, &mut report)
                        .await
                        .unwrap();
                    assert_eq!(report["calls_today"], 0);
                }
            }
        };
        let public = async {
            timeout(Duration::from_secs(5), gate)
                .await
                .unwrap()
                .unwrap();
            let health = timeout(Duration::from_secs(3), crate::health(State(store.clone())))
                .await
                .expect("public health waited for history")
                .unwrap()
                .0;
            assert_eq!(health["status"], "ok", "{phase}");
            assert_eq!(health["memory_maintenance_last_success_at"], Value::Null);
            assert!(!health.to_string().contains("private-dream"));
            assert!(health["runtime_work"].get("active_work_count").is_none());
            assert!(health.get("memory_consistency").is_none());
            assert!(health.get("memory_dream_worker").is_none());
            let (code, _) = timeout(Duration::from_secs(3), crate::ready(State(store.clone())))
                .await
                .expect("readiness waited for history");
            assert_eq!(code, axum::http::StatusCode::OK);
            resume.send(()).unwrap();
        };
        tokio::join!(detail, public);
        db.lock_handle().await.unwrap().remove_progress_handler();
    }
}
