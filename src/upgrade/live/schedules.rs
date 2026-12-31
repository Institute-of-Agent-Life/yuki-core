//! Reminders and recurring tasks people set.
use super::{Import, Row, may_stay};
use crate::{Result, work::schedule::Trigger};
use serde_json::Value;
use sqlx::SqliteConnection;
use std::collections::HashMap;

/// What the previous image had begun of one task.
#[derive(Default)]
struct Begun {
    /// Runs whose outcome nobody knows. They count against the task's limit.
    open: i64,
    /// Its next occurrence is among those that began, or were settled.
    next: bool,
}

/// Where a task stands once whatever began is taken as done.
struct Standing {
    status: &'static str,
    due: Option<i64>,
    runs: i64,
    note: Option<&'static str>,
}

/// What becomes of a task whose time came while nothing ran: a single one is over, and a recurring one goes on
/// at its next time. The same holds when it was paused. Answers with the state and the next time.
fn missed(
    trigger: &Trigger,
    status: &'static str,
    planned: i64,
    zone: &str,
    clock: i64,
) -> (&'static str, Option<i64>) {
    if matches!(trigger, Trigger::Once { .. } | Trigger::After { .. }) {
        return ("failed", None);
    }
    match trigger.after_completion(planned, clock, zone) {
        Ok(Some(due)) => (status, Some(due)),
        _ if status == "active" => ("blocked", None),
        _ => (status, None),
    }
}

/// Settle once more, when the Host first opens this store: between the upgrade and now a time can have come.
pub(crate) async fn overdue(db: &mut SqliteConnection, clock: i64) -> Result<()> {
    let tasks: Vec<(i64, String, i64, String, String)> = sqlx::query_as(
        "SELECT s.id,s.status,s.next_due,v.trigger_json,v.zone FROM schedules s JOIN schedule_versions v ON v.schedule=s.id AND v.version=s.version
         WHERE s.status IN('active','paused') AND s.next_due<=?",
    )
    .bind(clock)
    .fetch_all(&mut *db)
    .await?;
    for (id, status, planned, trigger, zone) in tasks {
        let status = if status == "paused" {
            "paused"
        } else {
            "active"
        };
        let (status, due) = match serde_json::from_str::<Trigger>(&trigger) {
            Ok(trigger) => missed(&trigger, status, planned, &zone, clock),
            Err(_) => ("blocked", None),
        };
        sqlx::query("UPDATE schedules SET status=?,next_due=? WHERE id=?")
            .bind(status)
            .bind(due)
            .bind(id)
            .execute(&mut *db)
            .await?;
    }
    Ok(())
}

fn standing(row: &Row, trigger: &Trigger, begun: &Begun, zone: &str, clock: i64) -> Standing {
    let planned = row.time("next_run_at");
    let limit = row.number("max_runs");
    // Claimed for a run that was not written down yet.
    let claimed = row.text("claimed_by").is_some() && planned.is_some() && !begun.next;
    let begun_next = begun.next || claimed;
    let mut now = Standing {
        status: match row.string("status").as_str() {
            "active" => "active",
            "paused" => "paused",
            "completed" => "completed",
            "cancelled" => "cancelled",
            "failed" => "failed",
            _ => "blocked",
        },
        due: planned,
        runs: row.number("run_count").unwrap_or(0) + begun.open + i64::from(claimed),
        note: begun_next.then_some("also_had_begun_its_next_run_which_is_not_repeated"),
    };
    if !matches!(now.status, "active" | "paused") {
        now.due = None;
        return now;
    }
    if matches!(trigger, Trigger::Once { .. } | Trigger::After { .. }) {
        if begun_next || begun.open > 0 || planned.is_none_or(|planned| planned <= clock) {
            // It ran, may have run, or its time has passed. Nobody is reminded late or twice.
            now.status = "failed";
            now.due = None;
            now.note = Some(if begun_next || begun.open > 0 {
                "also_had_begun_its_only_run_which_is_not_repeated"
            } else {
                "also_was_due_while_nothing_ran_and_is_over"
            });
        }
        return now;
    }
    // A recurring run nobody made while Yuki was stopped is missed, as it was before.
    if let Some(planned) = planned.filter(|planned| begun_next || *planned <= clock) {
        (now.status, now.due) = missed(trigger, now.status, planned, zone, clock);
    }
    if limit.is_some_and(|limit| now.runs >= limit) {
        now.status = "completed";
        now.due = None;
    } else if now.due.is_none() && now.status == "active" {
        now.status = "blocked";
    }
    now
}

impl Import {
    /// Whether the version that runs still says where and for whom, as it was allowed then. The previous image
    /// refused to run one that did not, and neither the task's own row nor the message that asked for it is that
    /// proof. `asked` is the Bot that message came through.
    fn authorized(&self, row: &Row, version: &Row, owner: &str, place: u32, asked: &str) -> bool {
        let Some(scene) = version
            .json("authority_snapshot_json")
            .filter(Value::is_object)
        else {
            return false;
        };
        let bot = version.text("canonical_presence_id");
        let here = &self.places[place as usize];
        let account = |id: &str| {
            self.stages
                .get(id)
                .filter(|stage| stage.person.is_none())
                .map(|stage| stage.account.as_str())
        };
        let agrees = |name: &str, wanted: &dyn Fn(&str) -> bool| match &scene[name] {
            Value::Null => true,
            Value::String(value) => wanted(value),
            _ => false,
        };
        let conversation = scene["canonical_conversation_id"].as_str();
        // A group's number has to be there, and be this group's. A private conversation has none.
        let group = match (&here.group, &scene["current_group_id"]) {
            (None, Value::Null) => true,
            (Some(group), Value::String(number)) => serde_json::from_str::<[String; 3]>(group)
                .is_ok_and(|[platform, _, own]| crate::identity::native(&platform, number) == own),
            _ => false,
        };
        group
            && conversation.is_some_and(|id| self.conversations.get(id) == Some(&place))
            && row
                .text("canonical_conversation_id")
                .is_none_or(|id| Some(id) == conversation)
            && bot.is_some_and(|bot| {
                account(bot).is_some_and(|bot_account| {
                    [
                        row.text("canonical_presence_id"),
                        here.bot.as_deref(),
                        Some(asked),
                    ]
                    .into_iter()
                    .flatten()
                    .all(|other| account(other) == Some(bot_account))
                        && agrees("canonical_presence_id", &|id| {
                            account(id) == Some(bot_account)
                        })
                })
            })
            && agrees("canonical_creator_person_id", &|id| self.same(id, owner))
            && agrees("principal_kind", &|kind| kind == "person")
            && agrees("canonical_space_id", &|space| {
                here.group.as_ref().is_some_and(|group| {
                    self.spaces
                        .get(space)
                        .is_some_and(|groups| groups.contains(group))
                })
            })
    }

    pub(super) async fn schedules(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let mut begun = HashMap::<i64, Begun>::new();
        for row in self
            .rows(
                "automation_runs",
                "WHERE status='running' OR scheduled_for=(SELECT next_run_at FROM automations a WHERE a.id=automation_id)",
            )
            .await?
        {
            let task = begun
                .entry(row.number("automation_id").unwrap_or(0))
                .or_default();
            task.open += i64::from(row.string("status") == "running");
            let next: Option<String> =
                sqlx::query_scalar("SELECT next_run_at||'' FROM automations WHERE id=?")
                    .bind(row.number("automation_id"))
                    .fetch_optional(&mut self.source)
                    .await?
                    .flatten();
            task.next |= next.as_deref().and_then(super::milliseconds) == row.time("scheduled_for")
                && next.is_some();
        }
        let clock = super::now();
        // The message that asked for a task, and the ended execution of its answer.
        let mut asked = HashMap::<i64, String>::new();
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
            if !self.roots.contains_key(&owner) {
                self.leave("automations", "left_out_owner_unknown", id);
                continue;
            }
            // The Host runs a task with the authority of the message that asked for it.
            let Some((event, said, person)) = row.number("source_event_id").and_then(|event| {
                let said = *self.said.get(&event)?;
                Some((event, said, self.speaker(said)?.to_owned()))
            }) else {
                self.leave(
                    "automations",
                    "left_out_the_message_that_asked_is_not_here",
                    id,
                );
                continue;
            };
            // Where it answers. The same conversation, or nowhere: another one could be a wider audience.
            if let Some(place) = row.text("canonical_conversation_id")
                && self.conversations.get(place) != Some(&said.place)
            {
                self.leave(
                    "automations",
                    "left_out_it_answers_in_another_conversation",
                    id,
                );
                continue;
            }
            if !self.same(&person, &owner) {
                self.leave("automations", "left_out_somebody_else_asked", id);
                continue;
            }
            // The last version is what runs.
            let version = self
                .rows(
                    "automation_versions",
                    &format!("WHERE automation_id={id} ORDER BY version DESC LIMIT 1"),
                )
                .await?;
            let script = version
                .first()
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
            let mut now = standing(
                &row,
                &trigger,
                begun.get(&id).unwrap_or(&Begun::default()),
                &zone,
                clock,
            );
            let asked_of: String = sqlx::query_scalar("SELECT bot_stage FROM events WHERE id=?")
                .bind(event)
                .fetch_one(&mut *db)
                .await?;
            let name = script["name"]
                .as_str()
                .filter(|name| !name.trim().is_empty());
            let sources: Vec<_> = [Some(event), said.cause, said.answered]
                .into_iter()
                .flatten()
                .collect();
            let names = self.names(&sources);
            // A task that names somebody who was forgotten keeps its number and no word.
            let tells = [Some(goal), name]
                .into_iter()
                .flatten()
                .all(|words| may_stay(&names, words));
            if !tells {
                if matches!(now.status, "active" | "paused") {
                    now.status = "blocked";
                    now.due = None;
                }
                now.note = Some("also_named_somebody_who_was_forgotten");
            } else if matches!(now.status, "active" | "paused")
                && !version.first().is_some_and(|version| {
                    self.authorized(&row, version, &owner, said.place, &asked_of)
                })
            {
                now.status = "blocked";
                now.due = None;
                now.note = Some("also_stopped_nothing_proves_its_authority");
            }
            if let Some(note) = now.note {
                self.leave("automations", note, id);
            }
            let execution = match asked.get(&event) {
                Some(execution) => execution.clone(),
                None => {
                    let execution = crate::identity::new_id(db).await?;
                    sqlx::query("INSERT INTO executions(id,source,original_actor,state) VALUES(?,?,?,'completed')")
                        .bind(&execution)
                        .bind(event)
                        .bind(&person)
                        .execute(&mut *db)
                        .await?;
                    super::untraced(db, &execution).await?;
                    asked.insert(event, execution.clone());
                    execution
                }
            };
            sqlx::query(
                "INSERT INTO schedules(id,owner,creator_execution,entry,status,next_due,run_count,max_runs,created) VALUES(?,?,?,?,?,?,?,?,?)",
            )
            .bind(id)
            .bind(&owner)
            .bind(&execution)
            .bind(&self.place(said).entry)
            .bind(now.status)
            .bind(now.due)
            .bind(now.runs)
            .bind(row.number("max_runs"))
            .bind(row.time("created_at"))
            .execute(&mut *db)
            .await?;
            sqlx::query("INSERT INTO schedule_versions(schedule,version,goal,name,trigger_json,zone) SELECT id,version,?2,?3,?4,?5 FROM schedules WHERE id=?1")
                .bind(id)
                .bind(tells.then_some(goal))
                .bind(name.filter(|_| tells))
                .bind(serde_json::to_string(&trigger)?)
                .bind(&zone)
                .execute(&mut *db)
                .await?;
            sqlx::query("INSERT OR IGNORE INTO schedule_sources(schedule,version,event) SELECT id,version,?2 FROM schedules WHERE id=?1")
                .bind(id)
                .bind(event)
                .execute(&mut *db)
                .await?;
            self.count("automations", "added");
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn stands(trigger: Value, row: Value, begun: Begun) -> (&'static str, bool, i64) {
        let Value::Object(row) = row else {
            unreachable!()
        };
        let trigger = serde_json::from_value(trigger).unwrap();
        let clock = super::super::milliseconds("2026-05-02 00:00:00.000000").unwrap();
        let now = standing(&Row(row), &trigger, &begun, "Asia/Shanghai", clock);
        (now.status, now.due.is_some(), now.runs)
    }

    #[test]
    fn nothing_that_began_or_is_past_runs_again() {
        let once = json!({"type":"once","local_datetime":"2026-05-03T09:00:00+08:00"});
        let daily = json!({"type":"daily","hour":9,"minute":0});
        let task = |due: &str, limit: Value| json!({"status":"active","next_run_at":due,"run_count":1,"max_runs":limit});
        let (past, future) = ("2026-05-01 01:00:00.000000", "2026-05-03 01:00:00.000000");
        let quiet = Begun::default;
        let open = || Begun {
            open: 1,
            next: true,
        };
        for (name, trigger, row, begun, wanted) in [
            (
                "a reminder to come",
                &once,
                task(future, Value::Null),
                quiet(),
                ("active", true, 1),
            ),
            (
                "a reminder that is past",
                &once,
                task(past, Value::Null),
                quiet(),
                ("failed", false, 1),
            ),
            (
                "a reminder that began",
                &once,
                task(future, Value::Null),
                open(),
                ("failed", false, 2),
            ),
            (
                "a daily task",
                &daily,
                task(past, json!(3)),
                quiet(),
                ("active", true, 1),
            ),
            (
                "a daily task in its last run",
                &daily,
                task(future, json!(2)),
                open(),
                ("completed", false, 2),
            ),
            (
                "a daily task that began",
                &daily,
                task(future, json!(3)),
                open(),
                ("active", true, 2),
            ),
        ] {
            assert_eq!(stands(trigger.clone(), row, begun), wanted, "{name}");
        }
    }
}
