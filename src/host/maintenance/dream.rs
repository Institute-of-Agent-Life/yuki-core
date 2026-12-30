//! Plugin publication records the approved additions in one installed scope.
//! It never invokes the operator's all-audiences resident/profile publisher.
use super::{Change, preview, scope::Granted};
use crate::{
    Result,
    memory::{self, facts::Edit},
};
use serde_json::{Value, json};
use sqlx::{Row, SqliteConnection};

fn key(value: &Value) -> Result<&str> {
    value
        .as_str()
        .filter(|s| !s.is_empty() && s.trim() == *s)
        .ok_or_else(|| "original Dream identifier required".into())
}

pub(super) async fn apply(db: &mut SqliteConnection, c: &Change, g: &Granted) -> Result<Value> {
    if g.policy.write_subject.is_none()
        || !g.policy.methods.contains("maintenance.evidence")
        || !g.policy.methods.contains("maintenance.extract.apply")
    {
        return Err("Dream requires evidence and explicit apply authority".into());
    }
    let scope = key(&c.params["scope"])?;
    let operation = c.params.get("operation").map(key).transpose()?;
    let run = if let Some(op) = operation {
        sqlx::query_scalar::<_, String>(
            "SELECT run FROM maintenance_dream_operations WHERE plugin=? AND operation=?",
        )
        .bind(&c.plugin)
        .bind(op)
        .fetch_one(&mut *db)
        .await?
    } else {
        key(&c.params["run"])?.to_owned()
    };
    let row = sqlx::query(
        "SELECT status,operations,published_state_event_id,published_at,rolled_back
        FROM maintenance_dream_runs WHERE plugin=? AND revision=? AND scope=? AND run=?",
    )
    .bind(&c.plugin)
    .bind(&g.revision)
    .bind(scope)
    .bind(&run)
    .fetch_optional(&mut *db)
    .await?;
    if c.method == "maintenance.dream.begin" {
        if let Some(ref previous) = row {
            if previous.get::<&str, _>("status") != "running" {
                return Err("Dream already finished".into());
            }
        } else {
            sqlx::query(
                "INSERT INTO maintenance_dream_runs(plugin,revision,scope,run) VALUES(?,?,?,?)",
            )
            .bind(&c.plugin)
            .bind(&g.revision)
            .bind(scope)
            .bind(&run)
            .execute(db)
            .await?;
        }
        return Ok(json!({"run":run,"status":"running","replayed":row.is_some()}));
    }
    let row = row.ok_or("original scoped Dream required")?;
    let status: &str = row.get("status");
    let original: Vec<String> = serde_json::from_str(row.get("operations"))?;
    if c.method == "maintenance.dream.publish" {
        let desired = key(&c.params["status"])?;
        let operations: Vec<String> = serde_json::from_value(c.params["operations"].clone())?;
        let replayed = status != "running";
        if replayed
            && (desired != status || original != operations || row.get::<bool, _>("rolled_back"))
        {
            return Err("Dream publication conflict".into());
        }
        if desired == "failed" && !operations.is_empty() {
            return Err("failed Dream cannot publish additions".into());
        }
        for op in &operations {
            if op.trim() != op {
                return Err("original apply identifier required".into());
            }
            if !replayed {
                sqlx::query(
                    "INSERT INTO maintenance_dream_operations(plugin,run,operation) VALUES(?,?,?)",
                )
                .bind(&c.plugin)
                .bind(&run)
                .bind(op)
                .execute(&mut *db)
                .await?;
            }
            additions(
                db,
                c,
                g,
                op,
                if replayed {
                    Action::Check
                } else {
                    Action::Publish
                },
            )
            .await?;
        }
        if !replayed {
            sqlx::query(
                "UPDATE maintenance_dream_runs SET status=?,operations=? WHERE plugin=? AND run=?",
            )
            .bind(desired)
            .bind(serde_json::to_string(&operations)?)
            .bind(&c.plugin)
            .bind(&run)
            .execute(&mut *db)
            .await?;
            if desired == "completed" {
                super::mark_success(db).await?;
            }
        }
        let (mark,at): (Option<i64>,Option<String>) = sqlx::query_as(
            "SELECT published_state_event_id,published_at FROM maintenance_dream_runs WHERE plugin=? AND run=?")
            .bind(&c.plugin).bind(&run).fetch_one(db).await?;
        return Ok(
            json!({"run":run,"status":desired,"operations":operations,"replayed":replayed,
            "published_state_event_id":mark,"published_at":at}),
        );
    }
    if !matches!(status, "completed" | "partial_failed") {
        return Err("published Dream required".into());
    }
    let operations = match operation {
        Some(op) => vec![op.to_owned()],
        None => original,
    };
    let mut replayed = !operations.is_empty() || row.get::<bool, _>("rolled_back");
    let mut retracted = 0;
    for op in &operations {
        let done: bool = sqlx::query_scalar(
            "SELECT rolled_back FROM maintenance_dream_operations
            WHERE plugin=? AND run=? AND operation=?",
        )
        .bind(&c.plugin)
        .bind(&run)
        .bind(op)
        .fetch_one(&mut *db)
        .await?;
        if done {
            continue;
        }
        replayed = false;
        retracted += additions(db, c, g, op, Action::Retract).await?;
        sqlx::query(
            "UPDATE maintenance_dream_operations SET rolled_back=1 WHERE plugin=? AND operation=?",
        )
        .bind(&c.plugin)
        .bind(op)
        .execute(&mut *db)
        .await?;
    }
    if !replayed {
        sqlx::query("UPDATE maintenance_dream_runs SET rolled_back=1 WHERE plugin=? AND run=?")
            .bind(&c.plugin)
            .bind(&run)
            .execute(db)
            .await?;
    }
    Ok(json!({"run":run,"operations":operations,"retracted":retracted,"replayed":replayed}))
}

#[derive(Clone, Copy)]
enum Action {
    Check,
    Publish,
    Retract,
}

async fn additions(
    db: &mut SqliteConnection,
    c: &Change,
    g: &Granted,
    op: &str,
    action: Action,
) -> Result<usize> {
    let row = sqlx::query(
        "SELECT p.id,p.purpose,p.execution,p.actions,a.result FROM maintenance_apply a
        JOIN maintenance_previews p ON p.id=a.preview AND p.plugin=a.plugin
        WHERE a.plugin=? AND a.operation=? AND p.revision=? AND p.scope=? AND p.state='ready'
        AND p.purpose IN ('dream','distill')",
    )
    .bind(&c.plugin)
    .bind(op)
    .bind(&g.revision)
    .bind(c.params["scope"].as_str())
    .fetch_one(&mut *db)
    .await?;
    if !g.policy.purposes.contains(row.get::<&str, _>("purpose")) {
        return Err("Dream input purpose unavailable".into());
    }
    preview::validate_inputs(db, c, g, row.get("id")).await?;
    let actions: Vec<Edit> = serde_json::from_str(row.get("actions"))?;
    let result: Value = serde_json::from_str(row.get("result"))?;
    let applied = result["applied"]
        .as_array()
        .ok_or("missing apply receipts")?;
    for item in applied {
        let ordinal = item["ordinal"].as_u64().ok_or("missing approval ordinal")? as usize;
        let receipt = &item["receipt"];
        if !matches!(actions.get(ordinal), Some(Edit::Add { .. }))
            || receipt["revision"] != 1
            || receipt["outcome"] != "active"
        {
            return Err("only original additions can be published".into());
        }
        let fact = key(&receipt["fact"])?;
        memory::scope::writable(db, &g.reader, fact).await?;
        let current = memory::facts::read(db, &g.reader, Some(fact), "", 1, false, true).await?;
        let value = &current["items"][0];
        if value["revision"] != 1
            || value["status"] != "active"
            || value["conflict_state"] != "clear"
            || value["readable_evidence"] == 0
        {
            return Err("Dream fact changed or unavailable".into());
        }
        let proof = key(&value["proof"])?;
        match action {
            Action::Publish => {
                sqlx::query("INSERT INTO maintenance_dream_facts(plugin,operation,fact,proof) VALUES(?,?,?,?)")
                    .bind(&c.plugin).bind(op).bind(fact).bind(proof).execute(&mut *db).await?;
            }
            Action::Check | Action::Retract => {
                sqlx::query("SELECT 1 FROM maintenance_dream_facts WHERE plugin=? AND operation=? AND fact=? AND proof=?")
                    .bind(&c.plugin).bind(op).bind(fact).bind(proof).fetch_one(&mut *db).await?;
                if matches!(action, Action::Retract) {
                    let edit = Edit::Retract {
                        fact: fact.to_owned(),
                        revision: 1,
                        proof: proof.to_owned(),
                    };
                    memory::facts::edit(
                        db,
                        &g.reader,
                        row.get("execution"),
                        &g.policy.actor,
                        &format!("dream-rollback:{fact}"),
                        &edit,
                        true,
                    )
                    .await?;
                }
            }
        }
    }
    Ok(applied.len())
}
