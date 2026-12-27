//! CORE-062 probes stopped schema slices. No runtime, dispatch worker or provider is started.
use super::*;

const EFFECT_INDEX: &str = "ix_runtime_effects_work_unresolved";
const OUTBOUND: &str = "ix_chat_events_unreferenced_outbound";
const PUBLICATION: &str = "ix_memory_dream_runs_published_state_event_id";

async fn inspect(db: &mut SqliteConnection, predicate: &str) -> Result<Value> {
    let revisions: Vec<String> = sqlx::query_scalar("SELECT version_num FROM alembic_version")
        .fetch_all(&mut *db)
        .await?;
    let unsupported = json!({"status": "unsupported"});
    let [revision] = revisions.as_slice() else {
        return Ok(unsupported);
    };
    let version = revision.as_str();
    if !matches!(version, "0156" | "0171" | "0174" | "0181") {
        return Ok(unsupported);
    }
    let indexes: std::collections::BTreeMap<String, String> =
        sqlx::query_as::<_, (String, String)>(
            "SELECT name, sql FROM sqlite_schema WHERE type = 'index' AND sql IS NOT NULL",
        )
        .fetch_all(&mut *db)
        .await?
        .into_iter()
        .collect();
    let indexed = version >= "0174";
    let expected = format!(
        "CREATE INDEX {EFFECT_INDEX} ON runtime_work_effects (work_id, effect_key) WHERE {predicate}"
    );
    if !indexes.contains_key("ix_autonomy_runs_reconcile")
        || indexes.contains_key(OUTBOUND) != (version >= "0171")
        || indexes.contains_key(PUBLICATION) != (version == "0181")
        || indexes.get(EFFECT_INDEX) != indexed.then_some(&expected)
    {
        return Ok(unsupported);
    }
    let effects: Vec<(String, String)> = sqlx::query_as(
        "SELECT effect_key, receipt_json FROM runtime_work_effects WHERE work_id=? ORDER BY effect_key",
    )
    .bind("w")
    .fetch_all(&mut *db)
    .await?;
    let query = format!(
        "SELECT effect_key FROM runtime_work_effects WHERE work_id=? AND {predicate} ORDER BY effect_key"
    );
    let plan = sqlx::query(&format!("EXPLAIN QUERY PLAN {query}"))
        .bind("w")
        .fetch_all(&mut *db)
        .await?;
    let uses_index = plan
        .iter()
        .any(|row| row.get::<&str, _>("detail").contains(EFFECT_INDEX));
    let unresolved: Vec<String> = sqlx::query_scalar(&query)
        .bind("w")
        .fetch_all(&mut *db)
        .await?;
    let published: Option<i64> = if version == "0181" {
        sqlx::query_scalar(
            "SELECT published_state_event_id FROM memory_dream_runs ORDER BY published_at DESC LIMIT 1",
        )
        .fetch_optional(&mut *db)
        .await?
        .flatten()
    } else {
        None
    };
    let keys: Vec<_> = effects.iter().map(|(key, _)| key).collect();
    let receipts: std::collections::BTreeMap<_, _> = effects
        .iter()
        .map(|(key, receipt)| (key, receipt))
        .collect();
    Ok(json!({
        "status": "read_only", "revision": version, "indexed": uses_index, "unresolved": unresolved,
        "effect_keys": keys, "retained_receipts": receipts, "published": published,
        "indexes": indexes.keys().collect::<Vec<_>>()
    }))
}

#[tokio::test]
#[ignore = "CORE-062 supplies deidentified copies and checks the original bytes after closing"]
async fn read_stopped_copies() {
    let root = PathBuf::from(std::env::var_os("YUKI_WRITER_TEST_DATA").unwrap());
    let lock: Value =
        serde_json::from_str(include_str!("../../../baseline/v4/upstream-0181.lock.json")).unwrap();
    let predicate = lock["effects"]["predicate"].as_str().unwrap();
    let mut readings = serde_json::Map::new();
    for entry in std::fs::read_dir(&root).unwrap() {
        let path = entry.unwrap().path();
        if path.extension() != Some(std::ffi::OsStr::new("sqlite")) {
            continue;
        }
        let options = SqliteConnectOptions::new()
            .filename(&path)
            .read_only(true)
            .immutable(true);
        let mut db = SqliteConnection::connect_with(&options).await.unwrap();
        let reading = inspect(&mut db, predicate).await.unwrap();
        db.close().await.unwrap();
        readings.insert(path.file_stem().unwrap().to_str().unwrap().into(), reading);
    }
    std::fs::write(
        root.join("readings.json"),
        serde_json::to_vec(&readings).unwrap(),
    )
    .unwrap();
}
