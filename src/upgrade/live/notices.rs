//! What the previous image's watchdog had found and told, so that nobody hears it a second time.
use super::Import;
use crate::Result;
use serde_json::{Value, json};
use sqlx::SqliteConnection;
use std::collections::HashSet;

/// Problems of the Host itself, which both versions name alike.
const HERE: [&str; 4] = ["loop_", "component:", "protocol_storage_", "automation:"];

/// How a turn stands here. One that was under way may have been read, so it is never sent again.
fn standing<'a>(state: &'a str, reason: Option<&'a str>) -> (&'a str, Option<&'a str>) {
    match state {
        "running" => ("unknown", Some("delivery_unknown")),
        state => (state, reason),
    }
}

impl Import {
    /// An issue about a Work, a delegation or an operation stays behind with it: it is not here, so no check
    /// finds it and nobody is told of it again. The others keep the turn that told them.
    pub(super) async fn notices(&mut self, db: &mut SqliteConnection) -> Result<()> {
        let mut issues = Vec::new();
        let mut told = HashSet::new();
        // Of two people who are one by now, what was told to either counts.
        for row in self
            .rows(
                "watchdog_issues",
                "ORDER BY coalesce((SELECT state IN('running','finished','unknown') FROM proactive_turns t
                  WHERE t.id=turn_id),0) DESC,opened,issue_key",
            )
            .await?
        {
            let key = row.string("issue_key");
            let Some(person) = self.roots.get(&row.string("person_id")).cloned() else {
                self.leave("watchdog_issues", "left_out_person_unknown", key);
                continue;
            };
            if !HERE.iter().any(|prefix| key.starts_with(prefix)) {
                self.leave("watchdog_issues", "left_out_its_work_is_not_here", key);
                continue;
            }
            if let Some(id) = key.strip_prefix("automation:") {
                let here: bool =
                    sqlx::query_scalar("SELECT EXISTS(SELECT 1 FROM schedules WHERE id=?)")
                        .bind(id.parse::<i64>().unwrap_or(0))
                        .fetch_one(&mut *db)
                        .await?;
                if !here {
                    self.leave("watchdog_issues", "left_out_its_task_is_not_here", key);
                    continue;
                }
            }
            let mut facts = row.json("facts_json").unwrap_or_else(|| json!({}));
            if facts.get("run_id").is_some() {
                // Runs of the previous image are not here, and their numbers would name others.
                facts["run_id"] = Value::Null;
            }
            let turn = row.text("turn_id").map(str::to_owned);
            told.extend(turn.clone());
            issues.push((person, key, row.moment("opened"), facts, turn));
        }
        for row in self.rows("proactive_turns", "ORDER BY created,id").await? {
            let id = row.string("id");
            let kind = row.string("source_kind");
            let Some(person) = self.roots.get(&row.string("person_id")).cloned() else {
                self.leave("proactive_turns", "left_out_person_unknown", id);
                continue;
            };
            if !matches!(kind.as_str(), "watchdog" | "own_tasks") {
                self.leave("proactive_turns", "left_out_of_another_kind", id);
                continue;
            }
            let state = row.string("state");
            if !told.contains(&id) && matches!(state.as_str(), "pending" | "failed") {
                self.leave("proactive_turns", "left_out_it_has_nothing_to_tell", id);
                continue;
            }
            if state == "running" {
                self.leave(
                    "proactive_turns",
                    "also_was_under_way_and_is_not_repeated",
                    &id,
                );
            }
            let (state, reason) = standing(&state, row.text("reason"));
            sqlx::query(
                "INSERT INTO proactive_turns(id,kind,person,state,reason,attempts,created,started,updated) VALUES(?,?,?,?,?,?,?,?,?)",
            )
            .bind(&id)
            .bind(&kind)
            .bind(&person)
            .bind(state)
            .bind(reason)
            .bind(row.number("attempts").unwrap_or(0))
            .bind(row.moment("created").unwrap_or(0))
            .bind(row.moment("started"))
            .bind(row.moment("updated").unwrap_or(0))
            .execute(&mut *db)
            .await?;
            self.count("proactive_turns", "added");
        }
        for (person, key, opened, facts, turn) in issues {
            let added = sqlx::query(
                "INSERT OR IGNORE INTO watchdog_issues(person,issue_key,opened,facts,turn)
                  VALUES(?1,?2,?3,?4,(SELECT id FROM proactive_turns WHERE id=?5))",
            )
            .bind(&person)
            .bind(&key)
            .bind(opened.unwrap_or(0))
            .bind(facts.to_string())
            .bind(turn)
            .execute(&mut *db)
            .await?
            .rows_affected();
            if added == 1 {
                self.count("watchdog_issues", "added");
            } else {
                self.leave("watchdog_issues", "left_out_the_same_person_has_it", key);
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::standing;

    #[test]
    fn a_turn_under_way_is_not_sent_again() {
        let unknown = ("unknown", Some("delivery_unknown"));
        assert_eq!(standing("running", None), unknown);
        assert_eq!(standing("unknown", Some("delivery_unknown")), unknown);
        assert_eq!(standing("finished", None), ("finished", None));
        assert_eq!(
            standing("pending", Some("route_none")),
            ("pending", Some("route_none"))
        );
    }
}
