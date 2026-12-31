use crate::Result;
use serde_json::Value;
use sqlx::SqliteConnection;
/// A note keeps the references its writer gave: pointers of its own, which nothing reads back. Only an artifact is
/// looked up, and what the writer may read of it becomes a source of the Work (upstream `runtime/work_context_note.py`).
pub(super) async fn validate(
    conn: &mut SqliteConnection,
    work: &str,
    exec: &str,
    note: &Value,
) -> Result<()> {
    if note["version"].as_i64().is_some_and(|v| v != 1) {
        return Err("unsupported Work note version".into());
    }
    let actor: String =
        sqlx::query_scalar("SELECT coalesce(original_actor,origin) FROM executions WHERE id=?")
            .bind(exec)
            .fetch_one(&mut *conn)
            .await?;
    for section in ["facts", "unresolved", "next_steps"] {
        for fact in note[section].as_array().into_iter().flatten() {
            if fact["text"].as_str().is_none_or(|s| s.trim().is_empty()) {
                return Err("empty Work note fact".into());
            }
            let refs = fact["refs"]
                .as_array()
                .filter(|refs| !refs.is_empty())
                .ok_or("missing Work note refs")?;
            for reference in refs {
                let reference = reference.as_str().ok_or("invalid Work note ref")?;
                let Some(key) = reference.strip_prefix("artifact:") else {
                    continue;
                };
                let version: Option<String> = sqlx::query_scalar(
                    "SELECT version FROM tool_artifacts WHERE handle=? AND body IS NOT NULL",
                )
                .bind(key)
                .fetch_optional(&mut *conn)
                .await?;
                let Some(version) = version else { continue };
                if let Ok(source) =
                    crate::tools::results::authorize(conn, exec, &actor, key, &version).await
                {
                    super::tree::provenance(conn, work, &source).await?;
                }
            }
        }
    }
    Ok(())
}
