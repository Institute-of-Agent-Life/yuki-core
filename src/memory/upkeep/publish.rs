//! The night's choices, kept apart until their run ends. The layers' own run begins and finishes here, in the one
//! transaction that shows its result to everybody; nothing of a run that fails is ever shown.
use super::Run;
use crate::{Result, memory::layers};
use serde_json::{Value, json};
use sqlx::SqliteConnection;

/// Whether an operator's own run of the layers is under way.
pub(super) async fn busy(db: &mut SqliteConnection) -> Result<bool> {
    Ok(
        sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM memory_dream_runs WHERE status='running')")
            .fetch_one(db)
            .await?,
    )
}
async fn begin(db: &mut SqliteConnection, zone: &str) -> Result<(String, Value)> {
    let begun = layers::apply(db, &layers::Change::DreamBegin { zone: zone.into() }).await?;
    let run = begun["run"]
        .as_str()
        .ok_or("Dream run required")?
        .to_owned();
    Ok((run, begun))
}
async fn stage(db: &mut SqliteConnection, run: &str, outcome: Value) -> Result<Value> {
    let change = layers::Change::DreamStage {
        run: run.into(),
        outcome: Box::new(serde_json::from_value(outcome)?),
    };
    layers::apply(db, &change).await
}
/// What a run of the layers would ask about now. Nothing is begun.
pub(super) async fn due(db: &mut SqliteConnection, zone: &str) -> Result<Value> {
    sqlx::query("SAVEPOINT upkeep_due")
        .execute(&mut *db)
        .await?;
    let begun = begin(db, zone).await;
    undo(db, "upkeep_due").await?;
    Ok(begun?.1)
}
/// Why the layers would refuse this choice, tried and taken back. An operator's own run leaves it untried until this
/// one publishes.
pub(super) async fn rehearse(
    db: &mut SqliteConnection,
    zone: &str,
    outcome: &Value,
) -> Result<Option<String>> {
    if busy(db).await? {
        return Ok(None);
    }
    sqlx::query("SAVEPOINT upkeep_rehearsal")
        .execute(&mut *db)
        .await?;
    let tried = async {
        let (run, _) = begin(db, zone).await?;
        stage(db, &run, outcome.clone()).await
    }
    .await;
    undo(db, "upkeep_rehearsal").await?;
    Ok(tried?["profiles"][0]["code"].as_str().map(str::to_owned))
}
async fn undo(db: &mut SqliteConnection, name: &str) -> Result<()> {
    for word in ["ROLLBACK TO", "RELEASE"] {
        sqlx::query(&format!("{word} {name}"))
            .execute(&mut *db)
            .await?;
    }
    Ok(())
}

pub(super) async fn failed(db: &mut SqliteConnection, run: &str) -> Result<bool> {
    Ok(sqlx::query_scalar(
        "SELECT EXISTS(SELECT 1 FROM memory_upkeep_items WHERE run=? AND state='failed')",
    )
    .bind(run)
    .fetch_one(db)
    .await?)
}
/// A choice that was paid for and cannot be shown any more.
async fn refuse(
    db: &mut SqliteConnection,
    run: &str,
    kind: &str,
    work: &str,
    code: &str,
) -> Result<()> {
    // The numbers a code may be followed by say nothing to a reader.
    let code = code.split(':').next().unwrap_or(code);
    sqlx::query("UPDATE memory_upkeep_items SET state='failed',reason=? WHERE run=? AND kind=? AND work=? AND state='applied'")
        .bind(code).bind(run).bind(kind).bind(work).execute(db).await?;
    Ok(())
}

/// Whether what is due now is still what the call chose from. New facts may have come behind the offered ones: they
/// wait for the next night.
fn still(kind: &str, asked: &Value, chosen: &Value, begun: &Value) -> bool {
    let list = |value: &Value| value.as_array().cloned().unwrap_or_default();
    let rest = |due: &Value| {
        let offerable = list(&due["offerable"]);
        let mut pool = list(&due["pool"]);
        pool.retain(|number| !offerable.contains(number));
        pool
    };
    let (rows, owner) = match kind {
        "episodes" => (
            &begun["episodes"],
            asked["owner"].as_str().unwrap_or_default().to_owned(),
        ),
        "resident" => (
            &begun["resident"]["pending"],
            format!("space:{}", asked["space"].as_str().unwrap_or_default()),
        ),
        // The layers check a profile's version, facts and lock themselves.
        _ => return true,
    };
    let Some(now) = rows
        .as_array()
        .into_iter()
        .flatten()
        .find(|due| due["owner"] == owner.as_str())
    else {
        return false;
    };
    if kind == "resident" {
        let offered =
            list(&chosen["resident"][asked["space"].as_str().unwrap_or_default()]["offered"]);
        return now["kept"] == asked["kept"] && list(&now["unseen"]).starts_with(&offered);
    }
    let offered = list(&chosen["episodes"][owner.as_str()]["offered"]);
    now["needs_selection"] == true
        && now["room"] == asked["room"]
        && rest(now) == rest(asked)
        && list(&now["offerable"]).starts_with(&offered)
}

/// Publish what this run chose, each choice against the facts and the owner's settings as they stand now.
pub(super) async fn publish(db: &mut SqliteConnection, run: &Run) -> Result<()> {
    let held: Vec<(String, String, String, String, String)> = sqlx::query_as(
        "SELECT kind,work,subject,fingerprint,held FROM memory_upkeep_items WHERE run=? AND state='applied' AND held IS NOT NULL AND kind IN('resident','episodes','profile') ORDER BY ordinal",
    )
    .bind(&run.id)
    .fetch_all(&mut *db)
    .await?;
    if busy(db).await? {
        return if held.is_empty() {
            Ok(())
        } else {
            // Paid choices wait for it to end.
            Err(crate::refused("dream_run_in_progress"))
        };
    }
    let (dream, begun) = begin(db, &run.zone).await?;
    sqlx::query("UPDATE memory_upkeep_runs SET dream=? WHERE id=?")
        .bind(&dream)
        .bind(&run.id)
        .execute(&mut *db)
        .await?;
    for due in begun["resident"]["pending"]
        .as_array()
        .into_iter()
        .flatten()
    {
        // Only listed facts went: there is nothing to choose.
        if let Some(space) = due["owner"].as_str().and_then(|o| o.strip_prefix("space:"))
            && due["unseen"].as_array().is_none_or(Vec::is_empty)
        {
            let kept = json!({"resident":{space:{"offered":[],"selected":due["kept"]}}});
            stage(db, &dream, kept).await?;
        }
    }
    // Judged before any of them is written: a profile written here is no change to the call that read the older one.
    let mut chosen = vec![];
    for (kind, work, subject, fingerprint, held) in held {
        let held: Value = serde_json::from_str(&held)?;
        let subject: Value = serde_json::from_str(&subject)?;
        let stands = super::unchanged(db, "dream", &held, &fingerprint).await?;
        chosen.push((kind, work, subject, held, stands));
    }
    for (kind, work, subject, held, stands) in chosen {
        if !stands || !still(&kind, &subject, &held["outcome"], &begun) {
            refuse(db, &run.id, &kind, &work, "facts_changed").await?;
            continue;
        }
        let done = stage(db, &dream, held["outcome"].clone()).await?;
        if let Some(code) = done["profiles"][0]["code"].as_str() {
            refuse(db, &run.id, &kind, &work, code).await?;
        }
    }
    let status = if failed(db, &run.id).await? {
        "partial_failed"
    } else {
        "completed"
    };
    let change = layers::Change::DreamFinish {
        run: dream,
        outcome: Box::new(serde_json::from_value(json!({"status":status}))?),
        zone: run.zone.clone(),
    };
    let done = layers::apply(db, &change).await?;
    for (kind, rows) in [
        ("episodes", &done["rejected"]),
        ("episodes", &done["conflicts"]),
        ("resident", &done["resident"]["rejected"]),
    ] {
        for row in rows.as_array().into_iter().flatten() {
            let owner = row["owner"].as_str().unwrap_or_default();
            let work = if kind == "resident" {
                owner.strip_prefix("space:").unwrap_or(owner)
            } else {
                owner
            };
            let code = row["code"].as_str().unwrap_or("not_published");
            refuse(db, &run.id, kind, work, code).await?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_choice_stands_while_only_new_facts_came_behind_it() {
        let due = |offerable: Value, pool: Value, room: i64| json!({"owner":"space:red","needs_selection":true,"offerable":offerable,"pool":pool,"room":room});
        let asked = due(json!([4, 5]), json!([1, 4, 5]), 10);
        let chosen = json!({"episodes":{"space:red":{"offered":[4, 5],"selected":[4]}}});
        let begun = |now: Value| json!({"episodes":[now]});
        let stands = |now: Value| still("episodes", &asked, &chosen, &begun(now));
        assert!(stands(asked.clone()));
        assert!(stands(due(json!([4, 5, 9]), json!([1, 4, 5, 9]), 10)));
        // An owner's change of the impressions, or an episode that went, is another question.
        assert!(!stands(due(json!([4, 5]), json!([2, 4, 5]), 10)));
        assert!(!stands(due(json!([5]), json!([1, 5]), 10)));
        assert!(!stands(due(json!([4, 5]), json!([1, 4, 5]), 9)));
        assert!(!still("episodes", &asked, &chosen, &json!({"episodes":[]})));
    }
}
