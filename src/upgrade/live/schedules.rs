//! Reminders and recurring tasks people set.
use super::{Import, Step};
use crate::{Result, work::schedule::Trigger};
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::{HashMap, HashSet};

impl Import {
    pub(super) async fn schedules(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let mut versions = HashMap::new();
        for row in self
            .rows("automation_versions", "ORDER BY automation_id,version")
            .await?
        {
            // The last one is what runs.
            versions.insert(row.number("automation_id").unwrap_or(0), row);
        }
        let started: HashSet<(i64, Option<i64>)> = self
            .rows("automation_runs", "")
            .await?
            .iter()
            .map(|row| {
                (
                    row.number("automation_id").unwrap_or(0),
                    row.time("scheduled_for"),
                )
            })
            .collect();
        let clock = super::now();
        for row in self.rows("automations", "ORDER BY id").await? {
            let id = row
                .number("id")
                .ok_or_else(|| crate::refused("automations.id cannot be read"))?;
            if row.string("creator_kind") == "self" {
                // The Host lets Yuki plan for herself only in a conversation an operator registered.
                self.leave("automations", "left_out_yuki_set_it_herself", id);
                continue;
            }
            let owner = row.string("canonical_creator_person_id");
            let asked = row.number("source_event_id");
            if self.withheld.contains(&owner)
                || asked.is_some_and(|event| self.erased.contains(&event))
            {
                self.count("automations", "withheld_forgotten_here");
                continue;
            }
            let Some(owner) = self.persons.get(&owner).cloned() else {
                self.leave("automations", "left_out_owner_unknown", id);
                continue;
            };
            let script = versions
                .get(&id)
                .and_then(|version| version.json("script_json"))
                .unwrap_or(Value::Null);
            let trigger = if script["trigger"].is_object() {
                &script["trigger"]
            } else {
                &script["schedule"]
            };
            let (Ok(trigger), Some(goal)) = (
                serde_json::from_value::<Trigger>(trigger.clone()),
                script["goal"]
                    .as_str()
                    .filter(|goal| !goal.trim().is_empty()),
            ) else {
                self.leave("automations", "left_out_its_task_cannot_be_read", id);
                continue;
            };
            let zone = script["timezone"]
                .as_str()
                .filter(|zone| zone.parse::<chrono_tz::Tz>().is_ok())
                .unwrap_or(&self.zone)
                .to_owned();
            let mut status = row.string("status");
            let mut due = row.time("next_run_at");
            // An occurrence that began in the previous image may have run, been paid for and been
            // answered. Its outcome is not known here, so it is not run again.
            let begun =
                due.is_some() && (row.text("claimed_by").is_some() || started.contains(&(id, due)));
            if let Some(planned) = due.filter(|_| begun) {
                due = trigger.after_completion(planned, clock, &zone)?;
                if due.is_none() && status == "active" {
                    status = "blocked".into();
                }
                self.leave(
                    "automations",
                    "also_had_begun_its_next_run_which_is_not_repeated",
                    id,
                );
            }
            // A recurring run nobody made while Yuki was stopped is missed, as it was before. A single
            // reminder is still owed.
            if let Some(planned) = due.filter(|planned| *planned <= clock)
                && let Some(next) = trigger.after_completion(planned, clock, &zone)?
            {
                due = Some(next);
            }
            if !matches!(status.as_str(), "active" | "paused") {
                due = None;
            } else if due.is_none() && status == "active" {
                status = "blocked".into();
            }
            let definition = json!([goal, script["name"], serde_json::to_string(&trigger)?, zone]);
            let given = json!([row.string("status"), definition, row.number("max_runs")]);
            let before = self.conflicts.len();
            let step = self
                .step(db, "automations", &id.to_string(), &given, || {
                    format!("scheduled task {id}")
                })
                .await?;
            let (target, write) = match step {
                Step::Insert => {
                    let Some(target) = self
                        .add_schedule(db, id, &owner, asked, (&status, due), &row)
                        .await?
                    else {
                        continue;
                    };
                    self.count("automations", "added");
                    (target, true)
                }
                Step::Follow(target) => {
                    self.count("automations", "updated");
                    sqlx::query("UPDATE schedules SET version=version+1,status=?,next_due=?,max_runs=?,run_count=max(run_count,?) WHERE id=?")
                        .bind(&status)
                        .bind(due)
                        .bind(row.number("max_runs"))
                        .bind(row.number("run_count").unwrap_or(0))
                        .bind(target.parse::<i64>()?)
                        .execute(&mut *db)
                        .await?;
                    (target.parse()?, true)
                }
                Step::Keep(target) => {
                    let target: i64 = target.parse()?;
                    let here: Option<String> =
                        sqlx::query_scalar("SELECT status FROM schedules WHERE id=?")
                            .bind(target)
                            .fetch_optional(&mut *db)
                            .await?;
                    if self.conflicts.len() > before && here.as_deref() == Some(status.as_str()) {
                        // Both came to the same end.
                        self.conflicts.truncate(before);
                    }
                    // What the previous image ran in the meantime is not run a second time.
                    sqlx::query("UPDATE schedules SET next_due=max(next_due,?1),run_count=max(run_count,?2) WHERE id=?3 AND status='active' AND ?1 IS NOT NULL AND next_due IS NOT NULL")
                        .bind(due)
                        .bind(row.number("run_count").unwrap_or(0))
                        .bind(target)
                        .execute(&mut *db)
                        .await?;
                    self.count("automations", "unchanged");
                    (target, false)
                }
                Step::Gone => {
                    self.count("automations", "erased_here");
                    continue;
                }
            };
            if !write {
                continue;
            }
            sqlx::query("INSERT INTO schedule_versions(schedule,version,goal,name,trigger_json,zone) SELECT id,version,?2,?3,?4,?5 FROM schedules WHERE id=?1")
                .bind(target)
                .bind(goal)
                .bind(script["name"].as_str().filter(|name| !name.trim().is_empty()))
                .bind(serde_json::to_string(&trigger)?)
                .bind(&zone)
                .execute(&mut *db)
                .await?;
            sqlx::query("INSERT OR IGNORE INTO schedule_sources(schedule,version,event) SELECT s.id,s.version,x.source FROM schedules s JOIN executions x ON x.id=s.creator_execution WHERE s.id=? AND x.source IS NOT NULL")
                .bind(target)
                .execute(&mut *db)
                .await?;
            self.remember("automations", &id.to_string(), &target.to_string(), &given);
        }
        Ok(())
    }

    /// The Host runs a task with the authority of the message that asked for it.
    async fn add_schedule(
        &mut self,
        db: &mut SqliteConnection,
        id: i64,
        owner: &str,
        asked: Option<i64>,
        (status, due): (&str, Option<i64>),
        row: &super::Row,
    ) -> Result<Option<i64>> {
        let said = asked
            .and_then(|event| self.said.get(&event))
            .filter(|said| said.message && said.person.is_some())
            .cloned();
        let Some(said) = said else {
            self.leave(
                "automations",
                "left_out_the_message_that_asked_is_not_here",
                id,
            );
            return Ok(None);
        };
        // Where it answers. The same conversation, or nowhere: another one could be a wider audience.
        if let Some(place) = row.text("canonical_conversation_id")
            && self.places.get(place).map(|place| &place.entry) != Some(&said.entry)
        {
            self.leave(
                "automations",
                "left_out_it_answers_in_another_conversation",
                id,
            );
            return Ok(None);
        }
        let person = said.person.unwrap_or_default();
        let same: bool = sqlx::query_scalar(
            "SELECT (SELECT coalesce(current_root,id) FROM persons WHERE id=?)=(SELECT coalesce(current_root,id) FROM persons WHERE id=?)",
        )
        .bind(&person)
        .bind(owner)
        .fetch_one(&mut *db)
        .await?;
        if !same {
            self.leave("automations", "left_out_somebody_else_asked", id);
            return Ok(None);
        }
        let execution: Option<String> =
            sqlx::query_scalar("SELECT id FROM executions WHERE source=?")
                .bind(said.id)
                .fetch_optional(&mut *db)
                .await?;
        let execution = match execution {
            Some(execution) => execution,
            None => {
                let execution = crate::identity::new_id(db).await?;
                sqlx::query("INSERT INTO executions(id,source,original_actor,state) VALUES(?,?,?,'completed')")
                    .bind(&execution)
                    .bind(said.id)
                    .bind(&person)
                    .execute(&mut *db)
                    .await?;
                sqlx::query("DELETE FROM control_trace_entries WHERE execution=?")
                    .bind(&execution)
                    .execute(&mut *db)
                    .await?;
                execution
            }
        };
        let target: i64 = sqlx::query_scalar(
            "INSERT INTO schedules(id,owner,creator_execution,entry,status,next_due,run_count,max_runs)
             VALUES(CASE WHEN EXISTS(SELECT 1 FROM schedules WHERE id=?1) THEN NULL ELSE ?1 END,?2,?3,?4,?5,?6,?7,?8) RETURNING id",
        )
        .bind(id)
        .bind(owner)
        .bind(&execution)
        .bind(&said.entry)
        .bind(status)
        .bind(due)
        .bind(row.number("run_count").unwrap_or(0))
        .bind(row.number("max_runs"))
        .fetch_one(&mut *db)
        .await?;
        if target != id {
            self.leave(
                "automations",
                "also_got_a_new_number",
                format!("{id}->{target}"),
            );
        }
        Ok(Some(target))
    }
}
